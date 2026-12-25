"""Core Agent class -- orchestrates SDK, memory, sessions, and channels."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import json
import logging
import math
import time
import weakref
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Coroutine, Literal, Mapping

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ProcessError,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

import guest_run
import plugin_env_conf
import plugin_registry
import role_tree
import tool_descriptions
from guest_run import GUEST_CHANNEL
from plugin_grants import (
    apply_profile_plan,
    grants_for_resolution,
    make_fail_closed_can_use_tool,
    profile_plan,
    sanitized_env_for_resolution,
)

from bus import BusMessage, MessageType
from channels import ChannelManager, DeliveryOutcome
from channels.tg_rich import FORMAT_GUIDE
from claude_runtime import (
    CLAUDE_CLI_PATH,
    REPLAY_USER_MESSAGES_ARG,
    SDK_MAX_BUFFER_SIZE,
    builtin_tools,
    brief_cache_env,
    cli_session_settings,
    idle_past_cache,
    main_extra_args,
    main_session_disallowed,
    main_session_settings,
    with_cross_session_tools_denied,
)
from config import AgentConfig, effort_for
from role_tree import (
    NO_HELPERS_NOTE, NOTE_MARK, MainIdentity, TreeBinding, TreeState, has_chat, main_name,
    note_message,
)
from specialist_registry import CLOSING_MARKER, DelegationComplete
from hooks import read_evidence_matchers, resolve_hooks
from output_boundary import (
    REPLY_MARKER_GUIDE, Admitted, ApprovalCut, IntentKind, TurnScope, casa_text,
    may_still_be_silence, strips_to_silence, without_unfinished_sentinel,
)
from log_cid import cid_var
import sdk_logging
from mcp_registry import McpServerRegistry
from channel_trust import channel_trust_display
from timekeeping import compose_turn_preamble, resolve_tz
from sensitivity import clearance_for_origin
from personality_types import SpeakerProvenance
from speaker_provenance import UserProvenance, provenance_from_mapping
from provenance import (
    ROUTING_KEYS, carry_route, route_context,
    strict_positive_id,
)
from session_gate import session_write_gate
from session_registry import (
    SessionRegistry,
    _is_uuid_scope,
    build_scoped_session_key,
    freshness_window,
)
from sdk_client_pool import (
    ManagedSdkClient,
    PoolClosing,
    PoolUnavailable,
    SdkClientPool,
)
from retry import RETRY_KINDS, _env_int, retry_sdk_call
from tokens import (
    BudgetTracker,
    estimate_tokens,
    extract_usage,
    format_turn_summary,
)
from error_kinds import (  # noqa: F401 — selected names are re-exported
    ApiErrorTurn,
    ErrorKind,
    VoiceToolLoopError,
    _classify_error,
    _USER_MESSAGES,
    api_error_kind,
)
from voice_turn_guard import VoiceTurnGuard

logger = logging.getLogger(__name__)

# #882: the container's graceful stop, as a fact about THE RUNNING RUNTIME.
#
# It is not per-Agent state: a generation a reload retired is no longer in
# runtime.agents but can still be serving a dispatched turn, and a specialist
# installed after the stop was declared must meet it too. It is not the pool's
# closing flag either — that flag cannot tell a container stop from a
# configuration reload, and reloads are routine, so keying a refusal on it
# would silently drop turns during every reload.
#
# Scoped to the event loop that declared it, because that IS the runtime: a
# later asyncio.run() in the same process is a different runtime and must not
# inherit a stop it never declared. Production has exactly one.
_STOPPING_RUNTIMES: "weakref.WeakSet" = weakref.WeakSet()


def begin_process_stop() -> None:
    """Declare the graceful stop. Idempotent and monotonic for this runtime."""
    try:
        _STOPPING_RUNTIMES.add(asyncio.get_running_loop())
    except RuntimeError:            # no running loop: nothing to declare it on
        pass


def process_stopping() -> bool:
    """Has THIS runtime declared its graceful stop?"""
    try:
        return asyncio.get_running_loop() in _STOPPING_RUNTIMES
    except RuntimeError:
        return False


# #573/#578/#579: the per-session-key write gate and the process-wide turn
# admission barrier both live in `session_gate` — module scope a reload cannot
# replace and no turn path can route around. Imported here (rather than
# defined here) so `session_registry`'s reset can reach the same instances
# without the lazy-import cycle this module already works around.
#
# #573 introduced the gate for SCHEDULED turns only. v0.208.0 makes it
# unconditional: the pool entry lock serializes turns within ONE pool, and a
# reload builds a second pool over the same key (#579), so the pool cannot be
# the serializer. See session_gate's module docstring for the mandated lock
# order.

# Module-level driver/provider/registry references written by casa_core.main
# so tool handlers can reach them without circular imports.
active_runtime = None             # CasaRuntime | None, set by casa_core.main (Task C.3)
active_session_registry = None    # SessionRegistry | None, set by casa_core.main (#411)

# Phase 3.1: delegating-turn origin. Set by Agent._process for the
# duration of a turn so the `delegate_to_agent` tool handler can read
# the channel/chat_id/cid/role/user_text of the outer user turn without
# threading them through function arguments. ContextVar semantics —
# asyncio.create_task snapshots the value, so late-completing specialist
# tasks still see the right origin.
origin_var: ContextVar[dict | None] = ContextVar("origin_var", default=None)

# Reserved provenance markers `_process` copies from the bus context onto the
# turn's origin snapshot. All of them are server-set and stripped from any
# external context by `provenance.sanitize_external_context`, so whatever
# reaches here is Casa's own value. A marker NOT named here never reaches
# `origin_var`, and every gate that reads the origin therefore cannot see it —
# which is the fail-closed direction, and also why adding a marker means adding
# it here as well as at its ingress.
#
#   synthetic / button_answer  — synthetic turn replay, inline-button answers
#   _origin_route / _origin_clearance — Release A containment (ingress + tier)
#   _operator_turn             — #283 live-operator marker for the spawn cap
#   _scheduled_delivery        — #485 Casa's own schedule fired this turn
#   _scheduled_epoch           — #573 the trigger-lifecycle epoch it fired under
#   plugin_setup_target        — #1015 the role a plugin-setup dispatch is FOR
#   plugin_erase_target / _artifact / _episode — #1046 the same for a
#                                plugin-erase dispatch, the artifact the tap
#                                named, and the erase run it belongs to
#   _webhook_deliver           — #1142 the webhook route's `deliver` enum
#: The origin key holding the occurrence key of the operator message a turn
#: opened with (set in code once its capture is durable, never copied from a
#: message's context); ``correct_memory`` marks that message.
MEMORY_OPENING_KEY = "_memory_opening_key"

COPIED_CONTEXT_MARKERS = (
    "synthetic", "button_answer", "_origin_route", "_origin_clearance",
    "_operator_turn", "_scheduled_delivery", "_scheduled_epoch",
    "plugin_setup_target",
    "plugin_erase_target", "plugin_erase_artifact", "plugin_erase_episode",
    "plugin_erase_subject", "plugin_erase_question",
    # #1038: the resolved disclosure a stored payload owes the turn that
    # sends it (stamped by the scheduler, the reminder sweep and delegation
    # synthesis; registered on the scope at mint as an InheritedNote).
    "_inherited_note",
    # #1142: the route's `deliver` enum, stamped at /webhook/{name} ingress.
    # Gates read it through ``TurnScope.delivers_to_operator``.
    "_webhook_deliver",
    # Browser executor §5.5: the operator's own typed words (Telegram
    # ingress); read by handoff.operator_words, and by
    # TelegramChannel._reply_parameters to check a reply's quote.
    "_operator_words",
    # The operator's inbound Telegram message, ``[bot_id, chat_id,
    # message_id]`` (Telegram ingress): what an answer sent later replies to.
    "_tg_request",
    # A summoned turn's group and its inline message (``provenance.GUEST_KEYS``):
    # read by the guest_access tool and by the keyboard seam that puts the
    # group's message in waiting. Dropped again wherever a run or a turn is
    # derived from this one (``provenance.drop_guest_markers``).
    "_guest_chat", "_guest_query",
    # The turn's route: the bot its replies go out through, decided where the
    # turn was born and carried by every turn derived from it.
    *ROUTING_KEYS,
    # Deliberately absent: a task's delivery (``provenance.TASK_KEYS``). A
    # turn this class runs is a conversation's — the resident's, or an
    # agent's in its own chat — never a task, so its posts go to its own chat.
    # A task's origin is built by its launcher from such a turn's origin and
    # stamped there; its result comes back here as a narration turn, which
    # is the requester's conversation again.
)

# Personality Task 14 / GH #199: the per-turn explanation draft. ``_build_options``
# is the ONLY seam that observes the selected prompt projection + the served
# memory view, so it stashes those fields here; ``_process`` reads the draft at
# end-of-turn and writes exactly one ``ExplanationStore.record()``. Same-task only
# — ``_build_options`` is awaited directly inside the turn coroutine (both the
# bypass path and via the pool's ``turn()``), so a mutable draft dict set here is
# visible where the record is written, exactly like ``origin_var``. A warm-reuse
# pool turn SKIPS ``_build_options`` and leaves the draft empty; ``_process`` then
# records only the deterministic projection/identity fields it can derive itself
# (honest partial record — no view was served, the cached prompt was reused).
# The per-turn correction note stashes the session's ledger and base.
_explain_draft_var: ContextVar[dict | None] = ContextVar(
    "casa_explain_draft", default=None,
)

# A specialist's own conversation runs on a specialist session: the turn
# decides its extras once (``specialist_session.session_env_and_pad``: the
# long-run compaction window and the pad) and the
# options build of that same turn applies them. Same-task, like the draft
# above; ``None`` on every other agent's turn.
_session_extras_var: ContextVar[Any] = ContextVar(
    "casa_session_extras", default=None,
)

#: Casa's prefix on each of its notes for the agent that owns a chat
#: (:mod:`chat_notes`), in the turn's notes block.
CHAT_NOTE_PREFIX = "(Casa) "

#: Casa's line on the turn that opens an agent's own chat: the operator's
#: first message there, whatever it says, so the agent says hello.
CHAT_OPENING_NOTE = "(Casa) The operator just opened your chat."

#: Casa's line on the turn that opens an agent's new chat after its bot was
#: replaced: the agent tells the operator in its own words.
CHAT_MOVED_NOTE = "(Casa) The operator just opened your new chat; your previous chat is closed."

#: The line above those notes: they are the agent's own record of what it did
#: in this chat for others, to recall as its own memory.
CHAT_NOTES_FRAME = ("What you did in this chat for others since you last spoke here — "
                    "your own memory, so recall it naturally, never as a note or a record:")

#: Casa's line on a turn the operator summoned in a group (``_guest_chat``):
#: where the answer shows, and where everything else goes. A summons from a
#: chat that is not a group (a private chat, named after the person it is
#: with when Telegram gives one) takes the second form.
_GUEST_CALL_TAIL = (" Your text answer is posted there; a card, a file or anything else "
                    "you send goes to your chat with them.")
GUEST_CALL_NOTE = "The person summoned you in the group «{title}»." + _GUEST_CALL_TAIL
GUEST_CALL_NOTE_CHAT = "The person summoned you in a chat with «{name}»." + _GUEST_CALL_TAIL
GUEST_CALL_NOTE_ELSEWHERE = "The person summoned you in another chat." + _GUEST_CALL_TAIL

#: What the chat a summons came from is shown when the answer went to the
#: person's own chat with the agent instead: the turn that answered also took
#: in something that chat never saw.
GUEST_ANSWERED_IN_CHAT = "I've answered in our chat."


def _projection_name_for_turn(channel: str, origin_route: str | None) -> str:
    """Name the bundle projection actually SERVED for this turn, in lockstep
    with ``prompt_compiler.projection_for`` — the function that selects the
    served projection on ``_build_options``' normal path (``webhook_trigger``
    → restricted_webhook, voice → voice, else text).

    Mg (whole-branch review): this MUST mirror ``projection_for``'s predicate
    (``origin_route == "webhook_trigger"``), NOT a broader
    ``channel == "webhook" and route != "invoke"`` test. ``_build_options``
    handles the untrusted-webhook short-circuit SEPARATELY and records
    "restricted_webhook" directly there (that path never reaches this
    function); every call site that DOES reach here — the warm-reuse pool
    record path and the normal-path stash — needs the projection
    ``projection_for`` chose, and ``projection_for`` deliberately falls back
    to the text surface for a missing/unknown webhook route rather than
    treating it as restricted."""
    if origin_route == "webhook_trigger":
        return "restricted_webhook"
    if channel == "telegram_guest":
        return "guest"
    if channel == "voice":
        return "voice"
    return "text"


# Type alias for the streaming callback
OnTokenCallback = Callable[[str], Awaitable[None]]


def _live_agent_directory() -> dict[str, str] | None:
    """Live role → persona display name, or ``None`` when tools is not
    initialized (see :func:`tools.agent_display_names`).

    Deferred import: ``tools`` imports ``agent`` for the origin ContextVar, so
    this cannot be a module-level import. It matches the other tools imports
    in this module, which are all function-local for the same reason.
    """
    from tools import agent_display_names
    return agent_display_names()


def _live_role_map() -> Mapping[str, AgentConfig]:
    """Every dispatchable agent's configuration by role, as it is now: a
    reload replaces the map, so it is read at each use, never kept."""
    import tools
    return tools._agent_role_map


#: The line waking each main that is being woken, by the main's session key:
#: its message id, and an event set when its turn has ended, however it ended
#: (``Agent.wake_main``).
_wake_turns: dict[str, tuple[str, asyncio.Event]] = {}


def _wake_turn_ended(message_id: str) -> None:
    """The turn of the message *message_id* is over: if it was a line waking
    a main, whoever waits for it goes on."""
    for key, (line_id, ended) in list(_wake_turns.items()):
        if line_id == message_id:
            del _wake_turns[key]
            ended.set()


def _close_plugin_calls(client_id: str | None, agent_id: str | None) -> None:
    """Close Casa's records of the plugin calls the session *client_id* made
    through its helper *agent_id* (``None``: the calls it made itself)."""
    if not client_id:
        return
    import operator_calls
    import result_broker
    operator_calls.CALLS.close_agent(client_id, agent_id)
    result_broker.STORE.close_agent(client_id, agent_id)


def _close_client_calls(client_id: str | None) -> None:
    """Close Casa's records of every plugin call of the session *client_id*."""
    if not client_id:
        return
    import operator_calls
    import result_broker
    operator_calls.CALLS.close_client(client_id)
    result_broker.STORE.close_client(client_id)


async def _wake_colleague(sender: str, role: str) -> str | None:
    """What the hook of *sender*'s main awaits before a message goes to
    *role*'s main: ``None`` once that colleague is there to take it, else the
    reason it cannot be reached. The colleague is the agent Casa runs for the
    role now (:meth:`Agent.wake_main`)."""
    from tools import _display_name_for_role
    colleague = (getattr(active_runtime, "agents", None) or {}).get(role)
    if colleague is None:
        return f"{_display_name_for_role(role)} can't be reached right now."
    return await colleague.wake_main(_display_name_for_role(sender))


# -- asking a main to carry on after a start or a loss ------------------------
#
# Casa keeps no record of the work a main had in flight. After it starts, an
# agent whose conversation would be resumed is asked to carry on, with one
# line of Casa's own (``role_tree.CARRY_ON_LINE``); so is an agent whose
# main's process was closed or lost with work in flight. The conversation is
# resumed to read the line, and Claude Code tells the agent which of its
# helpers did not finish. Both sets below live in memory only, keyed by the
# main's session key, and are empty when Casa starts.

#: The mains a turn of Casa's has resumed since Casa started or since their
#: client was last lost: a write of Casa's was taken up there (its echo). A
#: line that finds its main here has nothing to do: that turn was told by
#: Claude Code what did not finish.
_resumed_mains: set[str] = set()
#: The mains a line asking them to carry on is on its way to: from its
#: dispatch until its turn's ``_process`` has returned, however it ended.
_carry_on_owed: set[str] = set()
_carry_on_tasks: set[asyncio.Task] = set()
#: The notices of failed turns on their way to the person (``Agent._on_fact``).
_notice_tasks: set[asyncio.Task] = set()


class _NothingToResume(Exception):
    """A line asking a main to carry on found no conversation to resume: it
    ends where it stands, before a client, a memory view or a session entry
    is made for a conversation started afresh."""


async def _dispatch_carry_on(bus: Any, line: BusMessage, key: str) -> None:
    """Put *line* on the bus. A line that is not taken leaves its main free
    to be asked again."""
    taken: str | None = None
    try:
        taken = await bus.send_checked(line)
    except Exception:  # noqa: BLE001 — logged; the main can be asked again
        logger.warning("main session: the line asking %s to carry on was not "
                       "dispatched", line.target, exc_info=True)
    finally:
        if taken != "accepted":
            _carry_on_owed.discard(key)
    if taken not in (None, "accepted"):
        logger.warning("main session: the line asking %s to carry on was not "
                       "dispatched: %s", line.target, taken)


def carry_on_after_start(role: str) -> bool:
    """At a start: ask the agent Casa runs for *role* to carry on, when its
    chat with the operator is open and can be posted to now (as
    :meth:`Agent.wake_main` checks); one that cannot be a main is asked
    nothing (:meth:`Agent.ask_to_carry_on`). True when it was asked; the
    caller (the agent's Telegram endpoint) asks no more after that."""
    agent = (getattr(active_runtime, "agents", None) or {}).get(role)
    if agent is None or agent._chat_unreachable() is not None:
        return False
    agent.ask_to_carry_on()
    return True


async def schedule_line(owner_role: str, to_role: str, name: str, prompt: str) -> str | None:
    """A schedule of *owner_role*'s, named *name*, fired for *to_role*: write
    ``role_tree.SCHEDULE_LINE`` with its *prompt* into the main of the agent
    Casa runs for *to_role* now, marked with the schedule and its owner.
    ``None`` once the bus has taken the line (its turn is not waited for),
    else why it was not written (:func:`write_line`)."""
    return await write_line(
        to_role, role_tree.SCHEDULE_LINE.format(name=name, prompt=prompt),
        what=f"schedule {name}", schedule=name, schedule_owner=owner_role)


async def write_line(to_role: str, line: str, *, what: str, **marks: Any) -> str | None:
    """Write *line*, a line of Casa's own carrying *marks*, into the main of
    the agent Casa runs for *to_role* now; *what* names it in the log.
    ``None`` once the bus has taken the line (its turn is not waited for),
    else why it was not written: ``"no_agent"`` (Casa runs no agent for the
    role), ``"no_operator"`` (nobody to write for), ``"not_open"`` or
    ``"unreachable"`` (its chat cannot be posted to now, as
    :meth:`Agent.wake_main` checks it, or the bus did not take the line)."""
    from authz_grants import _live_operator_identity

    runtime = active_runtime
    agent = (getattr(runtime, "agents", None) or {}).get(to_role)
    if agent is None:
        return "no_agent"
    if _live_operator_identity() is None:
        return "no_operator"
    blocked = agent._chat_unreachable()
    if blocked is not None:
        return blocked
    identity = agent._own_main()
    bus = getattr(runtime, "bus", None)
    if identity is None or bus is None:
        return "unreachable"
    try:
        taken = await bus.send_checked(note_message(identity, line, **marks))
    except Exception:  # noqa: BLE001 — told as a line that could not be written
        logger.warning("%s: the line for %s was not dispatched", what, to_role,
                       exc_info=True)
        return "unreachable"
    if taken != "accepted":
        logger.warning("%s: the line for %s was not dispatched: %s",
                       what, to_role, taken)
        return "unreachable"
    return None


def _role_lookups(registry, live_names):
    """Return the ``(known, display_name)`` role lookups the prompt blocks use.

    ``live_names`` (role → display name of every dispatchable agent) decides
    when supplied; otherwise ``registry``; with neither, every role is known
    and named by its role id.
    """
    def _known(role: str) -> bool:
        if live_names is not None:
            return role in live_names
        return registry is None or registry.is_known(role)

    def _display_name(role: str) -> str:
        if live_names is not None:
            return live_names.get(role, role)
        return registry.role_to_name(role) if registry is not None else role

    return _known, _display_name


def _render_delegates_block(delegates, registry, *, live_names=None) -> str:
    """Render the <delegates> system-prompt block.

    Empty string when ``delegates`` is empty so callers can append
    unconditionally without polluting the prompt.

    #436: ``live_names`` — role → display name for every currently
    dispatchable agent — is AUTHORITATIVE for both membership and name when
    supplied. ``registry`` is the construction-time ``AgentRegistry``, and
    that object is immutable: a live Agent keeps the instance it was built
    with (``reload._construct_agent``), deliberately, so that a later
    ``runtime.agent_registry`` rebind cannot reach a running agent. Reloading
    a single role therefore refreshed the delegation role map while leaving
    every OTHER agent advertising its boot-time snapshot — renaming a persona
    left the assistant offering a name the resolver no longer accepted, which
    is #433's `delegation_not_declared` all over again for that one name.
    Deriving the advertised name and the accepted name from one live map at
    the point of USE makes that disagreement unrepresentable.

    ``registry`` remains the fallback for callers with no initialized tools
    module (unit tests; boot before ``init_tools``), which is why
    :func:`tools.agent_display_names` reports an empty map as ``None`` rather
    than as an empty directory — see its docstring for what that conflates.
    """
    if not delegates:
        return ""

    # A delegates.yaml entry may point at a specialist that is now disabled
    # (enabled: false) or removed. Such an agent is NOT callable — the
    # delegate_to_agent tool rejects it with unknown_agent — so do not advertise
    # it. Both sources hold exactly residents + ENABLED specialists; filter on
    # that. (Neither → back-compat: render every declared delegate.)
    _known, _display_name = _role_lookups(registry, live_names)

    visible = [d for d in delegates if _known(d.agent)]
    if not visible:
        return ""
    # #433: the ROLE ID leads. `delegate_to_agent` is keyed on the role, and
    # rendering the persona name first made the name the salient token — the
    # model addressed delegates by it and the ACL refused, reporting a
    # WIRING fault for what was only a naming mismatch. The persona name
    # stays visible (the model still has to map "ask Tina to..." onto a
    # role), but as the parenthetical. This converges with the
    # specialist-side renderer, `agent_loader._render_delegates_section`,
    # which has always emitted role ids only.
    lines = ["<delegates>"]
    for d in visible:
        name = _display_name(d.agent)
        label = f"{d.agent} ({name})" if name != d.agent else d.agent
        lines.append(f"- {label} — {d.purpose}")
        lines.append(f"  Delegate when: {d.when}")
    lines.append("</delegates>")
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class PromptSurface:
    """The STRUCTURAL part of a system prompt, rendered once per turn (#1029).

    The CLI pins a session's system prompt at creation: re-rendering a current
    prompt and handing it to a resumed session does not change what that session
    sees. So the blocks that describe what the agent can DO must be digested and
    gated at the resume decision — a changed surface starts a fresh session
    instead of silently keeping a stale one.

    Holds only blocks derived from config, the agent registry and resolved
    plugin state. The ``<memory>`` view and ``<channel_context>`` are
    deliberately NOT here: the view changes with every writer commit and the
    channel context per sender, and digesting them would retire sessions over
    and over, costing both the conversation and the cached prompt prefix. A
    resumed session's view is checked on its own (``memory.view.serve``).

    The BLOCKS and the DIGEST travel together, and `_build_options` splices
    these exact strings rather than re-rendering. Design round 1 reproduced the
    alternative: the surface read at the decision and the surface rendered after
    the options build's first await can differ (a reload lands between them), so
    a second render would store a digest describing a prompt the session never
    had, and retire it again on the next turn.

    ``tool_servers`` (#1091) extends the same rule to the one tool surface
    that changes under a running Casa: Home Assistant's, whose tools were
    renamed by an HA upgrade. A resumed session keeps calling the names in its
    own history, so a published change of tool NAMES must retire it. The
    triples are ``(server name, server config, surface digest)`` captured from
    the MCP registry when the turn is armed; their digests join the surface
    digest, and ``_build_options`` connects with exactly these configs, so a
    publication landing mid-turn never pairs new tools with an old identity.
    Empty for every role with no published surface, whose digest is then
    byte-identical to one computed without this field.

    ``reader`` is the turn's read clearance, and it joins the digest too: a
    session's prompt (its memory view, its channel context) is written for
    one reader, so a turn read at another clearance never reuses or resumes
    it — it starts a session at its own clearance. ``private`` adds nothing,
    so the operator's sessions keep the digest computed without it.

    ``main`` is what a role's main is told after its own prompt, its rules
    and its list of colleagues (``role_tree.main_prompt``), and joins the
    digest: a change of wiring starts the main's conversation afresh. Empty
    for every other session, whose digest is then the one computed without
    it."""
    delegates: str
    digest: str
    tool_servers: tuple = ()
    reader: str | None = None
    main: str = ""


def _render_prompt_surface(caller_role, delegates, registry, *, live_names=None,
                           allowed_tools=None,
                           tool_servers=(), reader=None,
                           main: MainIdentity | None = None,
                           name: str | None = None) -> PromptSurface:
    """Render the structural blocks and digest them as one immutable unit.

    For *main*, the role's main (*name* is the agent's display name): its
    rules and colleagues, from the live role map, and a ``<delegates>`` block
    of only the roles it cannot write to, and only when it holds the tool the
    block tells it to use."""
    shown = delegates
    if main is not None:
        role_map = _live_role_map()
        colleagues = role_tree.reach(caller_role, role_map)
        holds = allowed_tools is None or _DELEGATE_TOOL in allowed_tools
        shown = [d for d in delegates if d.agent not in colleagues] if holds else []
    delegates_block = _render_delegates_block(
        shown, registry, live_names=live_names,
    )
    main_block = ""
    if main is not None:
        main_block = role_tree.main_prompt(
            main, name or caller_role, role_map,
            delegates=bool(delegates_block) if holds else None)
    tool_servers = tuple(tool_servers)
    parts = [delegates_block]
    if tool_servers:
        parts.append("\x1e".join(
            f"{server}={surface}" for server, _config, surface in tool_servers
        ))
    if reader is not None and reader != "private":
        parts.append(f"reader={reader}")
    if main_block:
        parts.append(main_block)
    digest = "sha256:" + hashlib.sha256(
        "\x1f".join(parts).encode("utf-8")
    ).hexdigest()
    return PromptSurface(
        delegates=delegates_block, digest=digest,
        tool_servers=tool_servers, reader=reader, main=main_block,
    )


# The turn's single rendered surface. Set once in ``_process`` BEFORE the resume
# decision and read by the decision, the options build and the registration, so
# all three describe the same prompt. Unset (a direct call from a unit test, or
# any path that never armed it) means "render now" — internally consistent for
# that one call, which is all such a caller needs.
_prompt_surface_var: ContextVar[PromptSurface | None] = ContextVar(
    "casa_prompt_surface", default=None,
)


def _armed_surface_digest() -> str | None:
    """This turn's surface digest, or ``None`` when no surface is armed.

    ``None`` makes ``_resume_decision`` skip the surface gate entirely rather
    than read a missing digest as a mismatch — a path that never armed a
    carrier has no opinion about the surface and must not retire a session on
    the strength of not having looked."""
    surface = _prompt_surface_var.get()
    return surface.digest if surface is not None else None


def _carried_prompt_surface(caller_role, delegates, registry, *, live_names=None,
                            allowed_tools=None, main: MainIdentity | None = None,
                            name: str | None = None) -> PromptSurface:
    """This turn's surface: the carried one if armed, else a fresh render."""
    carried = _prompt_surface_var.get()
    if carried is not None:
        return carried
    return _render_prompt_surface(
        caller_role, delegates, registry, live_names=live_names,
        allowed_tools=allowed_tools, main=main, name=name,
    )


@dataclass(frozen=True, slots=True)
class SessionEntrySnapshot:
    """An immutable copy of a persisted session entry, decoded once under the
    entry lock so no later mutation of the source dict can bleed into a
    resume/retain decision (Task 9). ``binding_digest``/``speaker_provenance``/
    ``user_provenance`` are absent (``None``) on legacy pre-Task-9 entries."""
    agent: str
    sdk_session_id: str
    last_active: str | None
    scope_class: str | None
    binding_digest: str | None
    speaker_provenance: SpeakerProvenance | None
    user_provenance: SpeakerProvenance | None
    # #1029: absent (None) on every entry written before the surface gate.
    prompt_surface_digest: str | None = None
    # #1117: the session marker — True/False as written by register(), None
    # (UNKNOWN, never "not scheduled") on an entry written before it existed.
    scheduled: bool | None = None


@dataclass(frozen=True, slots=True)
class ResumeDecision:
    """The structured outcome of the resume gate. ``old`` is the stored
    session the gate judged (``None`` when there was none).

    ``reason="retiring"`` (#290) is never produced by
    :func:`_resume_decision` itself — it is the steer applied on top of it
    (by the pool, or by the bypass path) while a reset holds a retirement
    claim on the key."""
    action: Literal["resume", "new"]
    resume_sid: str | None
    old: SessionEntrySnapshot | None
    reason: Literal[
        "missing", "role_mismatch", "binding_mismatch",
        "prompt_surface_changed",
        "fresh", "expired", "invalid_entry", "retiring", "fault_streak",
    ]


def _decode_provenance(raw: object) -> SpeakerProvenance | None:
    if raw is None:
        return None
    try:
        return provenance_from_mapping(raw)
    except ValueError:
        return None  # a corrupt stored snapshot is treated as absent, never fabricated


def snapshot_session_entry(entry: dict | None) -> SessionEntrySnapshot | None:
    """Decode a persisted entry into an immutable snapshot, or ``None`` when
    there is nothing resumable (no entry / no sid / no agent)."""
    if not entry or not entry.get("sdk_session_id") or not entry.get("agent"):
        return None
    return SessionEntrySnapshot(
        agent=str(entry["agent"]),
        sdk_session_id=str(entry["sdk_session_id"]),
        last_active=entry.get("last_active"),
        scope_class=entry.get("scope_class"),
        binding_digest=entry.get("binding_digest"),
        speaker_provenance=_decode_provenance(entry.get("speaker_provenance")),
        user_provenance=_decode_provenance(entry.get("user_provenance")),
        prompt_surface_digest=entry.get("prompt_surface_digest"),
        scheduled=(entry.get("scheduled")
                   if isinstance(entry.get("scheduled"), bool) else None),
    )


def agent_home_for_role_id(role_id: str) -> str:
    """Map a canonical ``kind:slot`` role id to its on-disk agent home — the
    transcript cwd ``delete_session`` reads.

    Bare ``/config/agent-home/<slot>`` for EVERY kind (resident, specialist,
    executor) — this MUST stay byte-for-byte consistent with the actual
    provisioning in ``agent_home.py``'s ``provision_agent_home`` (``agent_dir
    = home_root / role``, a bare slug — no ``{kind}s/`` nesting) and with
    ``Agent._process``'s own ``agent_home = f"/config/agent-home/{self.config.role}"``
    derivation. Global slug uniqueness (enforced elsewhere) means bare slugs
    never collide across kinds, so the bare form is safe for all of them
    (executors get no provisioned home directory at all today, but any
    session-entry lookup for one must still resolve to the same bare path
    a resident/specialist would use). If a future plan changes the on-disk
    layout (e.g. nesting specialists under ``specialists/<slot>``), BOTH this
    function AND ``agent_home.py``'s provisioning must change together.

    Raises ``ValueError`` on a non-canonical (short, pre-Task-9) role
    string."""
    kind, separator, slot = role_id.partition(":")
    if separator != ":" or kind not in {"resident", "specialist", "executor"} or not slot:
        raise ValueError(f"invalid canonical role id {role_id!r}")
    return f"/config/agent-home/{slot}"


def speaker_provenance_for_role(cfg: AgentConfig) -> SpeakerProvenance:
    """Task 9 (finding 3): the ONE fallback policy for a config's own executing
    identity when ``cfg.speaker_provenance`` is unset — used at every
    ``SessionRegistry.register`` call site so a nullable ``cfg.speaker_provenance``
    never reaches ``register``'s non-null ``validate_speaker_provenance`` gate.

    - A resident (Task 8 always activates this) keeps its real persona identity.
    - ``cfg.kind == "executor"`` (never persona/binding-bearing per the taxonomy)
      gets a stable, honestly-labeled executor identity.
    - Anything else with NO activated binding yet (an unbound Plan-1 specialist,
      or an identity-less unit-test config) gets the explicit unattributed
      ``system`` identity — a VALID provenance (every field null) that is honest
      about "unattributed" rather than fabricating a persona. Resolves itself the
      moment Plan 2 populates ``cfg.speaker_provenance`` for specialists."""
    if cfg.speaker_provenance is not None:
        return cfg.speaker_provenance
    if cfg.kind == "executor" and cfg.role_id:
        return SpeakerProvenance(speaker_kind="executor", role_id=cfg.role_id)
    return SpeakerProvenance(speaker_kind="system")


#: #650: how many consecutive resumed trusted-ingress turns may evidence an
#: SDK fault before the resume decision stops resuming that session (fresh,
#: like an expired entry; what it said was captured as it happened). Env-tunable alongside
#: the retry knobs (SDK_RETRY_*); see docs/architecture/sdk-client-pool.md.
RESUME_FAULT_LIMIT: int = _env_int("SDK_RESUME_FAULT_LIMIT", 2)


# The silence predicates live in output_boundary (#1038 R2) — one definition
# for the final-reply admission, the #650 retry-tainted-silence paths, the
# resume-health verdict and the #666 stream hold, so none can drift. These
# names are the ones this module's callers and tests use.
_strips_to_silence = strips_to_silence
_may_still_be_silence = may_still_be_silence
_SILENCE_SENTINEL = "<silent/>"

# Channels whose turns ask the SDK for partial messages, so a reply reaches
# the user word by word as the model writes it.
_PARTIAL_CHANNELS = frozenset({"voice", "telegram"})


def _resume_fault_streak(entry: dict | None, sid: str | None) -> int:
    """The advisory #650 fault streak *entry* holds AGAINST *sid*, else 0.

    Tolerant parse: absent or malformed fields count as no streak, and a
    streak keyed to a different sid is inert (stale fields left behind by an
    older conversation must never bleed onto a new one).
    """
    if not entry or not sid or entry.get("resume_fault_sid") != sid:
        return 0
    try:
        return int(entry.get("resume_fault_streak", 0))
    except (TypeError, ValueError):
        return 0


def _resume_decision(
    channel: str, entry: dict | None, now: datetime, *,
    role_id: str, binding_digest: str,
    prompt_surface_digest: str | None = None,
) -> ResumeDecision:
    """Spec §3.3/§4.2 + personality Task 9: resume iff a stored entry exists,
    matches this config's ``{role_id, binding_digest}`` identity, AND is within
    its channel freshness window; anything else starts a new session.

    The role gate is checked BEFORE the digest gate so a legacy short-role
    entry (``"butler"``) is reported as ``role_mismatch`` against a canonical
    ``"resident:butler"`` lookup and never resumed. For a specialist/executor
    with no binding populated, both stored and looked-up ``binding_digest`` are
    ``""`` — the digest gate degrades to a no-op and resume falls back to
    role-id-only gating, byte-for-byte matching the prior behavior."""
    old = snapshot_session_entry(entry)
    if old is None:
        return ResumeDecision("new", None, None, "missing")
    if old.agent != role_id:
        return ResumeDecision("new", None, old, "role_mismatch")
    if (old.binding_digest or "") != (binding_digest or ""):
        return ResumeDecision("new", None, old, "binding_mismatch")
    # #1029: the structural prompt surface gate, sibling to the binding gate
    # above and checked after it so an identity change keeps reporting itself.
    # A session's system prompt is pinned by the CLI at creation, so a surface
    # that no longer matches cannot be corrected in place — the session has to
    # go.
    # A stored digest of None is a MISMATCH, not consent: every entry written
    # before this gate may be carrying exactly the stale prompt this closes,
    # and retiring it once is what lets an already-stuck conversation recover
    # on deploy. Callers that pass None (paths with no surface to speak for,
    # and tests of the older gates) opt out.
    if prompt_surface_digest is not None:
        if (old.prompt_surface_digest or "") != prompt_surface_digest:
            return ResumeDecision(
                "new", None, old, "prompt_surface_changed",
            )
    try:
        last = (
            datetime.fromisoformat(old.last_active)
            if isinstance(old.last_active, str) else None
        )
    except ValueError:
        last = None
    if last is not None and last.tzinfo is None:
        # A naive timestamp parses, but comparing it against the aware ``now``
        # would raise — treat it as invalid rather than guessing its zone.
        last = None
    if last is None:
        return ResumeDecision("new", None, old, "invalid_entry")
    if (now - last) <= freshness_window(channel):
        # #650: a fresh, identity-matching session that has repeatedly
        # evidenced SDK faults on resumed trusted-ingress turns is not
        # resumed again — it starts fresh, exactly like an expired entry.
        # The streak is advisory registry state written by
        # SessionRegistry.note_resume_health under the session write gate.
        if _resume_fault_streak(entry, old.sdk_session_id) >= RESUME_FAULT_LIMIT:
            return ResumeDecision("new", None, old, "fault_streak")
        return ResumeDecision("resume", old.sdk_session_id, old, "fresh")
    return ResumeDecision("new", None, old, "expired")


@dataclass(frozen=True)
class PluginBindingSnapshot:
    """§3.9/D2 (v0.74.0): ONE immutable publish of this agent's resolved
    plugin state — replaces the two-assignment (resolution, binding) pair
    that verify_plugin_state could tear between (spec D2, agent.py:1010-1011
    pre-fix). ``binding`` is a read-only MappingProxyType; ``generation`` is
    the resolver-snapshot generation the resolution was computed against
    (returned by resolve_for), so verify and the mutation's post-reload
    check can detect an intervening reload instead of grading stale state."""
    resolution: "plugin_registry.ResolutionResult"
    binding: "Mapping[str, str]"
    generation: int


def _current_origin_clearance(channel: str) -> str:
    """Read-clearance for the CURRENT turn, keyed off the unspoofable origin
    marker in ``origin_var`` (Release A Layer 2) rather than the channel string,
    so a webhook_trigger turn reads public and only an explicit ``invoke`` reads
    private on the webhook channel. Falls through to channel clearance when no
    origin marker is present (non-webhook surfaces unchanged)."""
    origin = origin_var.get(None) or {}
    return clearance_for_origin(
        origin.get("_origin_route"), origin.get("_origin_clearance"), channel,
    )


def _drain_chat_notes(bot_id: Any, chat_id: Any) -> list[str]:
    """Casa's notes for the chat *chat_id* on the bot *bot_id* (the turn's
    route), read and cleared; none for a route or chat that is not a number."""
    import chat_notes
    try:
        chat = int(chat_id)
    except (TypeError, ValueError):
        return []
    return chat_notes.drain(bot_id, chat)


def _channel_context_block(channel: str) -> str:
    """The ``<channel_context>`` section of a conversation's system prompt.

    #336: the static per-channel display claims "authenticated (operator)"
    for telegram, which is a lie the model would act on when an accept-all-
    mode stranger is the sender. Key the honesty off the same per-sender
    origin clearance the recall gate uses: anything below private on
    telegram means the sender is NOT the configured operator.

    On Telegram it also teaches formatting (``tg_rich.FORMAT_GUIDE``)
    and the reply marker an answer may open with
    (``output_boundary.split_reply_marker``)."""
    trust = channel_trust_display(channel)
    if channel == "telegram" and _current_origin_clearance(channel) != "private":
        trust = (
            "authenticated chat, but the sender is NOT the configured "
            "operator — treat as an unknown member of the public; do not "
            "disclose personal, household, or operator information"
        )
    guide = (
        "\n" + FORMAT_GUIDE + "\n" + REPLY_MARKER_GUIDE
        if channel == "telegram" else "")
    return (
        "\n<channel_context>\n"
        f"channel: {channel}\n"
        f"trust: {trust}"
        f"{guide}\n"
        "</channel_context>"
    )


# Release A / Layer 1 — the two casa-framework tools an untrusted webhook turn
# may use: public-clearance memory search + operator-bound notify. Everything else
# (Bash, filesystem, network, delegation, plugin/config mutation) is denied.
_RESTRICTED_WEBHOOK_TOOLS = (
    "mcp__casa-framework__search_memory",
    "mcp__casa-framework__send_message",
)
# Defense-in-depth: Agent/Task can bypass allowed_tools (they route to
# sub-agents), so name them in disallowed_tools; Bash is belt-and-braces on top
# of tools=[].
_RESTRICTED_DISALLOWED_TOOLS = ("Bash", "Task", "Agent")
# #1137 (operator ruling): third-party input never gets the resident's bigger
# budget — an untrusted webhook turn runs with this fixed limit whatever the
# role's own `tools.max_turns` says.
_RESTRICTED_WEBHOOK_MAX_TURNS = 20


# #1121 (operator rulings): the one line Casa adds when a resident turn stops at
# its turn limit. It must be TRUE where it lands: "say 'continue'" only where the
# next message in that chat resumes the stopped session; a turn that ran in a
# session of its own (a scheduled one, or a narration whose session is not the
# chat's) instead names the task and offers to redo it. Names come only from
# what the message already carries — never a lookup.
_LIMIT_CONTINUE = (
    "I hit my step limit before finishing — say 'continue' and I'll pick up "
    "where I stopped.")
_LIMIT_REDO = (
    "{subject} hit its step limit before finishing. Ask me if you want me to "
    "redo it.")
# #1142: a `deliver: operator` webhook fire cannot be redone on request — the
# payload is gone with the turn — so its line says what arrived and that its
# report may be incomplete.
_LIMIT_WEBHOOK = (
    "The '{name}' webhook fired, but I hit my step limit before finishing, so "
    "what I sent about it may be incomplete.")

# #1158 (INV-TRIG-021): the one message a `deliver: operator_always` fire still
# owes when its reply was silent or empty. Casa's template; the name is the
# server-stamped webhook name.
_SILENCE_FORBIDDEN_WEBHOOK = "The '{name}' webhook fired; I had nothing to add."


def _is_chat_id(value: Any) -> bool:
    """A real Telegram chat id (signed integer), not a session label."""
    if isinstance(value, int):
        return True
    return isinstance(value, str) and value.lstrip("-").isdigit()


def _limit_stop_line(msg: BusMessage, *, is_narration: bool,
                     resumable: bool) -> str:
    """The wording of the limit-stop line for *msg* (#1121). ``resumable`` is
    whether the next message where the line lands continues the stopped
    session."""
    ctx = msg.context or {}
    name = str(ctx.get("trigger") or "")
    if ctx.get("_origin_route") == "webhook_trigger":
        return _LIMIT_WEBHOOK.format(name=str(ctx.get("webhook_name") or ""))
    if is_narration:
        subject = f"My report on {msg.source}'s finished work"
        prefix = f"(report on {msg.source}'s finished work) "
    elif msg.type == MessageType.SCHEDULED:
        if msg.source == "reminder-sweep" and name:
            subject = f"Your reminder '{name}'"
        elif name:
            subject = f"Your scheduled task '{name}'"
        elif msg.source == "scheduled-ask":
            subject = "The follow-up to your answer to a scheduled question"
        else:
            subject = "Your scheduled task"
        return _LIMIT_REDO.format(subject=subject)
    else:
        synthetic = ctx.get("synthetic")
        if synthetic == "event_wake":
            prefix = (f"(event '{ctx.get('event', '')}' from "
                      f"{ctx.get('emitter', '')}) ")
        elif synthetic == "callback_nudge":
            prefix = "(plugin callback) "
        elif synthetic == "plugin_setup":
            prefix = "(plugin setup) "
        elif synthetic == "plugin_erase":
            prefix = "(plugin removal) "
        else:
            prefix = ""
        subject = "This request"
    if resumable:
        return prefix + _LIMIT_CONTINUE
    return _LIMIT_REDO.format(subject=subject)


_RESTRICTED_SEND_TOOL = "mcp__casa-framework__send_message"
_DELEGATE_TOOL = "mcp__casa-framework__delegate_to_agent"


def _delegation_id_of(block: Any) -> str | None:
    """#1207: the ``delegation_id`` at the TOP level of the JSON object Casa's
    ``delegate_to_agent`` returned as its one text item, or ``None`` for any
    other shape. The specialist's own words are a string value inside that
    object, so they can never supply it."""
    content = getattr(block, "content", None)
    if isinstance(content, list):
        texts = [item.get("text") for item in content
                 if isinstance(item, dict) and item.get("type") == "text"]
        if len(texts) != 1 or len(content) != 1:
            return None
        content = texts[0]
    if not isinstance(content, str):
        return None
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    did = payload.get("delegation_id") if isinstance(payload, dict) else None
    return did if isinstance(did, str) and did else None


def _delivers_to_operator(origin: dict) -> bool:
    """#1142: ``TurnScope.delivers_to_operator`` of the turn bound on
    *origin*; ``False`` when no scope is bound."""
    scope = origin.get("turn_scope")
    return isinstance(scope, TurnScope) and scope.delivers_to_operator


def build_restricted_webhook_options(
    *,
    model: str,
    role: str,
    system_prompt: str,
    max_turns: int,
    agent_home: str,
    resume_sid: str | None,
    delivers_to_operator: bool = False,
) -> ClaudeAgentOptions:
    """Build the LOCKED-DOWN options for an UNTRUSTED webhook turn (spec A4 /
    Release A Layer 1 — the primary containment boundary; Sol+Terra design r5).

    Third-party webhook content runs with NO plugins, NO external/managed hooks
    (``settings={"disableAllHooks": true}``; ``setting_sources=[]``), NO built-in
    tools (``tools=[]`` — ``allowed_tools`` alone is only auto-approval and would
    leave Bash reachable), NO skills, strict MCP config (no ambient ``.mcp.json``),
    ``permission_mode="dontAsk"``, and exactly two casa-framework tools. ``Agent``/
    ``Task`` are additionally disallowed (they bypass ``allowed_tools``). This
    closes the Bash→memory-store, Bash→transcript-file, and
    pre-tool-decision-hook bypasses that application-level memory gates cannot.

    #1142 (INV-TRIG-018): a ``deliver: operator`` turn's final reply is its
    delivery, so ``send_message`` is not offered — removed from BOTH the
    allowlist and the server the tool listing comes from (omitting it from
    ``allowed_tools`` alone leaves it listed and merely denied at call time),
    and named in ``disallowed_tools``.
    """
    from tools import create_casa_tools
    allowed = tuple(_RESTRICTED_WEBHOOK_TOOLS)
    disallowed = with_cross_session_tools_denied(_RESTRICTED_DISALLOWED_TOOLS)
    if delivers_to_operator:
        allowed = tuple(t for t in allowed if t != _RESTRICTED_SEND_TOOL)
        disallowed.append(_RESTRICTED_SEND_TOOL)
    casa_server = create_casa_tools(frozenset(allowed))
    return ClaudeAgentOptions(
        model=model,
        effort=effort_for(model),
        cli_path=CLAUDE_CLI_PATH,
        max_buffer_size=SDK_MAX_BUFFER_SIZE,
        system_prompt=system_prompt,
        allowed_tools=list(allowed),
        disallowed_tools=disallowed,
        permission_mode="dontAsk",
        max_turns=max_turns,
        mcp_servers={"casa-framework": casa_server},
        hooks={},
        cwd=agent_home,
        resume=resume_sid,
        setting_sources=[],
        skills=[],
        tools=[],
        strict_mcp_config=True,
        plugins=[],
        settings=cli_session_settings({"disableAllHooks": True}),
        can_use_tool=make_fail_closed_can_use_tool(role),
        include_partial_messages=False,
    )


# The note an engagement's outcome turn carries when Casa sends its answer as a
# reply to the request that asked for the work (the notice's ``_reply_to``).
REPLY_OPENING_NOTE = (
    "(Casa: your answer goes to the person as a reply to their request. Open it with "
    "\"Done.\" when the work finished, \"Stopped.\" when it was stopped, or "
    "\"Couldn't finish:\" and why when it did not finish.)")

# #926: the ONE statement that distinguishes the boot replay of a retained
# delegated answer from its live announcement. It must be true on every arm the
# replay can reach: the interrupted relay may have shown the user nothing (it
# died before its first token), a partial streamed draft (it died after one),
# or the whole answer whose acknowledgement was lost with the process
# (INV-JOB-010's accepted duplicate). "Not confirmed" is true of all three;
# "nothing was sent" would be false of two.
# #1049: appended when the delegation stopped on a protected call whose
# approval keyboard is (or was) in the operator's DM. This turn's origin can
# never use the operator's approval — a retry here is refused, and narrating
# that refusal told the operator to resend a call their approval was still
# waiting to run. Same instruction-not-description rule as the authz deny
# strings: no user-facing fact about the button to relay.
_AWAITING_APPROVAL_NOTE = (
    "\n{agent} stopped at an action that needs the operator's approval. On "
    "THIS turn do NOT retry that action, do NOT delegate it again, and say "
    "nothing about approvals: the operator's decision reaches you as its own "
    "message, and that message is where the action gets carried out.\n"
)

_REPLAY_REANNOUNCEMENT = (
    "This is a post-restart re-announcement. The delegation finished before a "
    "Casa restart, and full delivery of its result to the user has NOT been "
    "confirmed: they may have seen nothing, a partial draft, or the whole "
    "answer. The complete result text below is still owed to them — relay "
    "all of it, even if it appears in your conversation history. Do not "
    "dismiss it as a duplicate, summarise it, or supply only an ending; keep "
    "only your own framing concise."
)
# #1084: the replay statement of the terminal arms that carry no answer. At
# the base only the answer arm said it was a replay, so a failure replayed at
# boot read exactly like one that had just happened.
_REPLAY_OUTCOME_NOTICE = (
    "This is a post-restart re-announcement. This outcome was reached before "
    "a Casa restart, and its announcement to the user was never confirmed as "
    "delivered. Tell the user it is an earlier result being reported after a "
    "restart — do NOT present it as something that just happened."
)
# A converted orphan reached no outcome before the restart: the boot that
# found it still running recorded the loss. Nor is its first notice a
# RE-announcement, so it has its own statement.
_REPLAY_ORPHAN_NOTICE = (
    "This notice comes from Casa's restart recovery: the delegation was "
    "already lost when Casa came back up, and Casa has not confirmed that the "
    "user has been told. Do NOT present the loss as something that just "
    "happened."
)
_REPLAY_TIME_UNKNOWN = (
    "Casa has no record of when this outcome was recorded, so its age is "
    "unknown."
)

# #1084: the synthesis clock a replay's age is measured against, read once per
# replayed notice. A module seam so tests freeze it without patching `time`.
_replay_clock = time.time


def _approximate_age(seconds: float) -> str | None:
    """A coarse, floor-rounded age; None when the clock is behind the record."""
    if not math.isfinite(seconds) or seconds < 0:
        return None
    if seconds < 120:
        return "a minute"
    minutes = int(seconds // 60)
    if minutes < 120:
        return f"{minutes} minutes"
    hours = int(seconds // 3600)
    if hours < 48:
        return f"{hours} hours"
    return f"{int(seconds // 86400)} days"


def _chain_root_question(complete: DelegationComplete) -> str:
    """#1160: the question a narration turn's origin records — the one its
    completion's origin carried, i.e. the chain's root operator question, and
    never the synthesized notice (which quotes it). ``''`` when the origin
    carries none (a legacy row, a boot conversion); a non-string value is
    rendered the way the notice's own f-string quoted it."""
    raw = (complete.origin or {}).get("user_text")
    if raw is None:
        return ""
    return raw if isinstance(raw, str) else str(raw)


def _replay_time_sentence(complete: DelegationComplete, *, orphan: bool) -> str:
    """When Casa recorded a replayed outcome, as recorded (#1084).

    The time is the row's `terminal_at`: for a converted orphan that is the
    boot that converted it, so the sentence says when the LOSS was recorded
    and that the work may have stopped earlier. It is rendered in the zone and
    form of the turn's `<current_time>` envelope so the two compare directly.
    A missing or unusable time is said to be unknown — never replaced by
    another clock — and 0.0 is a time like any other."""
    recorded = complete.terminal_at
    when = None
    if isinstance(recorded, (int, float)) and not isinstance(recorded, bool):
        # #1087: the finiteness test is inside the guard too — an int too
        # large for a float (a persisted `10**400`) raises OverflowError
        # there, and a raise here would stop the notice becoming a prompt.
        try:
            if math.isfinite(recorded):
                when = datetime.fromtimestamp(recorded, resolve_tz())
        except (OverflowError, OSError, ValueError):
            when = None
    if when is None:
        return _REPLAY_TIME_UNKNOWN
    age = _approximate_age(_replay_clock() - recorded)
    sentence = (
        f"Casa recorded {'the loss' if orphan else 'this outcome'} at "
        f"{when.isoformat(timespec='seconds')}"
    )
    if age is not None:
        sentence += f" (about {age} ago)"
    if orphan:
        return sentence + "; the work may have stopped earlier."
    return sentence + "."


def _replay_statement(statement: str, complete: DelegationComplete, *,
                      orphan: bool = False) -> str:
    """The ONE block a boot replay inserts after the notice's header — the
    arm's statement with its recorded-time sentence folded in (INV-JOB-016)."""
    return (statement + " "
            + _replay_time_sentence(complete, orphan=orphan) + "\n\n")


class _TurnCapture:
    """What one conversation turn captures into memory: the text it opens
    with, at admission, and each text-bearing message the agent writes, as it
    is emitted (``memory/capture.py``), labelled with the agent's own kind (a
    resident, or a specialist in its own chat). Built only for a turn on a
    write-trusted channel. Every event's floor is the turn's read clearance,
    except a message the operator sent himself: it has no floor and is
    classified like any text, so what he says may reach a lower ledger.
    A capture failure is logged and never fails the turn.

    A text-bearing message ``send_message`` reports as sent is captured as
    one of the agent's own messages too, labelled the same (:meth:`sent`).

    The turn is a run (``memory/transcript_runs.py``): :meth:`register` puts
    its row in place before the opening's capture, :meth:`observe` names the
    session each stream message comes from before anything is captured from
    it, every capture is awaited as one of the run's obligations, and
    :meth:`close` (the turn's outermost ``finally``) confirms it.

    A record that captures nothing else (``Agent._keeps_sent``) holds one
    for :meth:`sent` alone: never registered, so its run has no row."""

    def __init__(self, *, role: str, msg: BusMessage, user_text: str,
                 origin: Mapping[str, Any], scheduled: bool,
                 delegated_result: bool,
                 speaker_kind: str = "resident") -> None:
        from memory import capture
        self._role = role
        #: How the agent's own messages are labelled: ``resident`` or
        #: ``specialist``, from the agent's configured kind.
        self._speaker_kind = speaker_kind
        self._msg = msg
        self._user_text = user_text
        self._scheduled = scheduled
        operator_authored = msg.trusted_user_origin is not None
        self._operator_authored = operator_authored
        self._origin_kind = capture.origin_kind_of(
            scheduled=scheduled, operator_authored=operator_authored,
            delegated_result=delegated_result,
            callback=msg.context.get("synthetic") == "callback_nudge")
        self._floor = clearance_for_origin(
            origin.get("_origin_route"), origin.get("_origin_clearance"),
            msg.channel)
        #: The key of the operator message this turn opened with, once
        #: captured; ``None`` for a turn no message of his opened.
        self.operator_key: str | None = None
        from memory import transcript_runs
        self.run = transcript_runs.unregistered(transcript_runs.RESIDENT,
                                                role=role)
        #: The session the turn's stream last named, whether or not the
        #: run's row took the name: what a sent message is filed under.
        self._session: str | None = None
        #: For a capture held for sends alone, which follows no stream: the
        #: session its main last announced.
        self.chat_session: Callable[[], str | None] | None = None

    @classmethod
    def for_turn(cls, **kw) -> "_TurnCapture | None":
        from channel_policy import writes_to_bank
        return cls(**kw) if writes_to_bank(kw["msg"].channel) else None

    async def register(self, directory: str) -> None:
        """The turn's row, before its first capture."""
        from memory import transcript_runs
        self.run = await transcript_runs.Run.start(
            transcript_runs.RESIDENT, role=self._role, directory=directory)

    async def observe(self, sdk_msg: Any) -> None:
        """Name the session *sdk_msg* comes from, before anything of it is
        captured (the init message is the first that names one)."""
        from memory import transcript_runs
        await self.name(transcript_runs.session_of(sdk_msg))

    async def name(self, sid: str | None) -> None:
        """Name *sid* before a pointer to it is published."""
        if sid:
            self._session = sid
        await self.run.name(sid)

    def close(self) -> None:
        self.run.close()

    async def opening(self) -> None:
        await self.run.kept(self._opening())

    async def message(self, text: str, sdk_msg: Any) -> None:
        await self.run.kept(self._message(text, sdk_msg))

    async def sent(self, text: str) -> None:
        """A message the agent sent with ``send_message`` (``tools.py``): the
        text is a tool argument, so no fold sees it. Kept as one of the
        turn's own messages, the model's text as it wrote it."""
        await self.run.kept(self._message(text, None))

    def _own_words(self, speaker: str) -> bool:
        """Whether the opening is a message the operator sent himself: the
        server-stamped ``_operator_words`` are this text. The floor exists
        for text Casa or a model wrote, which may carry what its session
        could read; a button tap carries Casa's option text and keeps it.
        What he sends — typed, forwarded or picked from an inline bot — is
        classified like any text (design §7)."""
        return (speaker == "operator"
                and self._msg.context.get("_operator_words")
                == self._user_text)

    async def _opening(self) -> bool:
        from delegated_memory import notice_from_excluded_role
        from memory import capture, eligibility, occurrence
        msg = self._msg
        try:
            rule = eligibility.admit(
                eligibility.Source.TURN, text=self._user_text,
                channel_writes=True, scheduled=self._scheduled,
                excluded_notice=notice_from_excluded_role(self._user_text))
            if rule is None:
                return True
            ctx = msg.context
            provider_id = ctx.get("message_id") if self._operator_authored \
                else None
            # An operator message is keyed by the bot that received it: the
            # route its endpoint stamped on the inbound turn. The key refuses
            # anything but a bot id, and the guard below logs that refusal.
            # A summons in a group runs as a turn of his own chat but carries
            # the group's message number, so the group is the key's chat:
            # otherwise it would collide with his own chat's message N.
            guest_chat = ctx.get("_guest_chat")
            key_chat = (guest_chat.get("id") if isinstance(guest_chat, dict)
                        else ctx.get("chat_id"))
            key = (occurrence.message_key(msg.channel, ctx.get("_tg_bot"),
                                          key_chat, provider_id)
                   if provider_id else None)
            if not self._operator_authored:
                speaker = "casa"
            elif ctx.get("_operator_turn") is True:
                speaker = "operator"
            else:
                speaker = "third_party"
            user_id = ctx.get("user_id")
            item = capture.event(
                source_key=key, role=self._role, channel=msg.channel,
                speaker_kind=speaker, origin_kind=self._origin_kind,
                text=self._user_text, eligibility=rule,
                origin_tier=None if self._own_words(speaker) else self._floor,
                scheduled=self._scheduled,
                speaker_id=None if user_id is None else str(user_id),
                speaker_name=ctx.get("user_name") if self._operator_authored
                else None,
                provider_message_id=None if provider_id is None
                else str(provider_id))
        except Exception:  # noqa: BLE001 — capture never fails a turn
            logger.exception("memory capture of a turn's opening failed")
            return False
        receipt = await capture.record(item)
        if receipt is not None and speaker == "operator":
            # The message correct_memory marks when he corrects memory in
            # this turn.
            self.operator_key = receipt.source_key
        return receipt is not None

    async def _message(self, text: str, sdk_msg: Any) -> bool:
        from memory import capture, eligibility
        try:
            rule = eligibility.admit(
                eligibility.Source.RESIDENT_MESSAGE, text=text,
                channel_writes=True)
            if rule is None:
                return True
            # A sent message comes with no stream message: it is of the
            # session the turn's stream last named, or, for a capture held
            # for sends alone, of the one its main last announced.
            if sdk_msg is not None:
                sid = getattr(sdk_msg, "session_id", None)
            else:
                sid = self._session or (
                    self.chat_session() if self.chat_session else None)
            item = capture.event(
                role=self._role, channel=self._msg.channel,
                speaker_kind=self._speaker_kind, speaker_id=self._role,
                origin_kind=self._origin_kind, text=text, eligibility=rule,
                origin_tier=self._floor, scheduled=self._scheduled,
                session_id=sid if isinstance(sid, str) and sid else None)
        except Exception:  # noqa: BLE001 — capture never fails a turn
            logger.exception("memory capture of a resident message failed")
            return False
        return await capture.record(item) is not None


def _offers_configurator_restart(handle):
    """A narration turn for a configurator run
    that needs a Casa restart is followed by the Restart now button, after the
    resident's own answer — whether or not it relayed the configurator's words."""
    @functools.wraps(handle)
    async def _handle(self, msg: BusMessage) -> BusMessage | None:
        if not (msg.type == MessageType.NOTIFICATION
                and isinstance(msg.content, DelegationComplete)):
            return await handle(self, msg)
        try:
            return await handle(self, msg)
        finally:
            if not process_stopping():
                import configurator_run
                await configurator_run.offer_restart(msg.content.delegation_id)
    return _handle


def _signals_reply_out(handle):
    """A turn says when its reply is out. The event handed to the turn is set
    on every way out of it — the reply delivered or failed, nothing to send, a
    raise, a cancellation — so a protected call's approval card that waits for
    the reply (``TurnScope.reply_out``) is never left waiting for a turn that
    is gone."""
    @functools.wraps(handle)
    async def _handle(self, msg: BusMessage) -> BusMessage | None:
        reply_out = asyncio.Event()
        try:
            return await handle(self, msg, reply_out)
        finally:
            reply_out.set()
    return _handle


def _reply_chat(channel: Any, context: dict) -> "tuple[int, int] | None":
    """The Telegram ``(bot id, chat id)`` a turn's reply is sent to: the bot
    of the endpoint the turn's route resolves to, and the chat its context
    names. ``None`` when either is not known (no route, no endpoint, a bot
    with no id yet, a context whose chat is a label rather than a chat)."""
    resolve = getattr(channel, "endpoint_for_route", None)
    chat_id = strict_positive_id(context.get("chat_id"))
    if resolve is None or chat_id is None:
        return None
    try:
        bot_id = resolve(context, site="reply_chat").bot_id
    except Exception:  # noqa: BLE001 — unknown: the turn's cards are not held
        return None
    if not isinstance(bot_id, int) or isinstance(bot_id, bool):
        return None
    return bot_id, chat_id


class Agent:
    """A Casa agent backed by the Claude Agent SDK."""

    def __init__(
        self,
        config: AgentConfig,
        session_registry: SessionRegistry,
        mcp_registry: McpServerRegistry,
        channel_manager: ChannelManager,
        agent_registry=None,
    ) -> None:
        self.config = config
        self._session_registry = session_registry
        self._mcp_registry = mcp_registry
        self._channel_manager = channel_manager
        self._agent_registry = agent_registry
        # Per-(session_id) over-budget streak tracker (spec 5.2 §5.2).
        # Per-instance so the assistant's and the butler's budgets stay
        # isolated even when the same channel serves both roles.
        self._budget_tracker = BudgetTracker()
        # When the turn the SDK started in this agent's main began, by the
        # session's key (monotonic milliseconds), for that turn's log line.
        self._sdk_turn_started: dict[str, float] = {}
        #: The session each main last announced, by its channel key: every
        #: turn of a main begins with an ``init`` that names it.
        self._main_session: dict[str, str] = {}
        # Unified plugin architecture (§3.3/§3.9): per-instance ONE-shot
        # snapshot of the registry resolution for this agent's tier:role
        # (resolution + {name: artifact_id} binding + resolver generation),
        # published by a SINGLE assignment in _get_plugin_resolution so a
        # concurrent verify can never observe a resolved agent with a
        # stale/empty binding (D2, v0.74.0). resolve_for reads the process
        # snapshot (refreshed by casa_reload BEFORE agent reconstruction),
        # so a fresh Agent (reload._construct_agent) always rebuilds this —
        # the cache can never surface a stale plugin set. The lock guards
        # concurrent turns from racing the first (off-loop) resolve.
        self._plugin_snapshot: PluginBindingSnapshot | None = None
        self._plugin_resolution_lock = asyncio.Lock()
        # Resolve hooks once at construction. HooksConfig.pre_tool_use
        # empty → default policy bundle (block_dangerous_bash + path_scope
        # scoped to cfg.cwd).
        #
        # #1036: a role with an inbound-file folder gets read access to
        # exactly that folder's ``ready/`` directory, appended to path_scope's
        # readable list. Every other role gets an empty tuple and keeps the
        # deny-everything default (a delegated turn runs on ITS agent's hooks,
        # so it cannot borrow this). A specialist's own conversation does not
        # use these hooks: its options come from the specialist builder, which
        # grants its own inbox from the same constructor (INV-FILE-002).
        # The grant is standing, not per turn. Everything under ready/ is a file
        # the operator chose to send this agent, and a document once read sits in
        # the session history like any tool result, so a per-turn grant would
        # protect nothing the conversation does not already hold.
        import agent_inbox
        # The files of this role's own plugins' skills are readable too
        # (plugin_registry.is_skill_file; INV-MCP-017).
        self._resolved_hooks = resolve_hooks(
            config.hooks, default_cwd=config.cwd,
            extra_readable=agent_inbox.grants_for(config.role)[0],   # S6: the one constructor
            skill_role=config.role,
        )

        # Warm SDK-client pool (spec 2026-07-11, AR-1..AR-10). One warm
        # conversation per channel_key, reconciled against the SessionRegistry
        # (the registry stays authoritative — the pool derives the resume
        # decision from a fresh read INSIDE turn() via ``_resume_decision``).
        # The reset listener gives the pool a chance to close (flush) a
        # key's warm subprocess when the registry is explicitly reset (AR-4).
        self._pool = SdkClientPool(
            session_registry,
            # A2: bind THIS agent's role into the resume decision — a role
            # mismatch (another resident's entry under the same channel_key,
            # impossible post-A2 collision-safety, but defense-in-depth) never
            # resumes.
            # #1029: the surface digest comes from the TURN's armed carrier,
            # read here inside the pool's no-await decision block — the same
            # object `_build_options` splices and `register` stores.
            decide=lambda ch, entry, now: _resume_decision(
                ch, entry, now,
                role_id=self.config.role_id,
                binding_digest=self.config.binding_digest,
                prompt_surface_digest=_armed_surface_digest(),
            ),
            origin_ctxvar=origin_var, cid_ctxvar=cid_var,
        )
        self._unsub_reset = session_registry.add_reset_listener(
            lambda key: self._pool.close_key(key, reset=True),
        )

        # Layer-5 capability boot log: one INFO line per Agent construction
        # (boot AND reload — reload._construct_agent builds a fresh Agent), so
        # a capability regression (a tool grant vanishing after a config_sync
        # reconcile, an MCP server going undeclared) is visible in `docker
        # logs` and diffable across deploys. Logs the CONFIGURED surface
        # (config.tools.allowed) — the thing that drifts vs runtime.yaml.
        # Skills are enabled via skills="all", not an allowed_tools entry
        # ((f) v0.69.9), so they don't appear here.
        # Best-effort: an observability line must never break construction.
        try:
            allowed = list(getattr(config.tools, "allowed", []) or [])
            logger.info(
                "agent_capabilities role=%s model=%s enabled=%s tool_count=%d "
                "tools=%s mcp_servers=%s",
                config.role, getattr(config, "model", "?"),
                getattr(config, "enabled", "?"),
                len(allowed), sorted(allowed),
                sorted(getattr(config, "mcp_server_names", []) or []),
            )
        except Exception:  # noqa: BLE001 — never let the boot log break boot
            logger.warning("agent_capabilities log failed for role=%s",
                           getattr(config, "role", "?"), exc_info=True)

    # ------------------------------------------------------------------
    # Public entry point (used as bus handler)
    # ------------------------------------------------------------------

    @_offers_configurator_restart
    @_signals_reply_out
    async def handle_message(
        self, msg: BusMessage, reply_out: asyncio.Event | None = None,
    ) -> BusMessage | None:
        """Process an inbound message and return a response BusMessage.

        If the channel supports streaming, tokens are delivered
        incrementally via ``on_token``.  The full response is sent after
        the SDK completes.

        *reply_out* is supplied by ``_signals_reply_out``, which sets it
        when this call is over, whichever way it ends.
        """
        # Phase 3.1: late-completion delegation NOTIFICATION — synthesize
        # a fresh turn so the delegating resident narrates the result
        # back to the user on the origin channel.
        # #1121: whether this turn narrates a completion is a fact about the
        # message that ARRIVED — synthesis rebinds it to a REQUEST that keeps
        # the origin's markers (an `/invoke` origin's route among them).
        is_narration = (
            msg.type == MessageType.NOTIFICATION
            and isinstance(msg.content, DelegationComplete)
        )
        # #1160: a narration turn's origin records the question its completion
        # carried — the chain's root — never the synthesized notice; read here,
        # before the rebind, and handed to ``_process`` as an argument only on
        # this branch, so no context key (settable at an ingress, or left behind
        # for a later turn) can ever supply it.
        process_kwargs: dict[str, Any] = {}
        if is_narration:
            process_kwargs["origin_question"] = _chain_root_question(msg.content)
            msg = self._synthesize_delegation_turn(msg)

        # #1038: one scope per dispatched turn — the one place a per-turn
        # output property lives. Minted AFTER the synthesis rebind (a
        # narration turn is its own turn) and BEFORE the streaming callback;
        # it rides ``msg.context`` under a reserved key so ``_process`` puts
        # the same object on the origin snapshot, where tool handlers and the
        # pooled client's read task find it.
        scope = TurnScope.mint(msg, self.config)
        msg.context["_turn_scope"] = scope
        # A line Casa itself wrote into the agent's main (``role_tree``). It
        # is a turn of that conversation like any other, and nothing the agent
        # answers to it is for the person: no draft (its scope is minted with
        # ``NoStream``), no reply, no line of Casa's about it. The agent still
        # posts on purpose, with its tools.
        is_note = msg.context.get("synthetic") == NOTE_MARK

        # Obtain a streaming callback from the channel (if available).
        # SCHEDULED turns are buffered: the agent thinks privately and
        # only the final text is sent. This prevents Telegram leaking
        # acknowledgement-style first tokens into the chat before the
        # prompt's silence check completes (spec 2026-04-28 §3.2 B.1).
        # #534: event wakes dispatch as CHANNEL_IN, so without the same
        # buffering their narration streams to the operator chat before
        # the sentinel gate below can suppress it. The `synthetic` marker
        # is ingress-unforgeable (INV-EV-006) — external input can never
        # opt itself out of streaming.
        on_token: OnTokenCallback | None = None
        # #1142 (INV-OUT-006): ONE (channel, context) pair for every output
        # path of this turn — streaming, the classified-error line, the final
        # reply, teardown. A `deliver: operator` webhook-trigger fire delivers
        # to the operator's Telegram (the channel its scope binds every send
        # to) with a FRESH context: the execution context's `chat_id` keys the
        # session and is never a destination, and a numeric one would
        # override the channel's own chat. The fresh context carries only the
        # turn's route, so the reply goes out through the bot the fire was
        # routed to at ingress. Every other turn: the message's own channel
        # and context, as before.
        if scope.delivers_to_operator:
            channel = self._channel_manager.get(scope.resolve_channel("webhook"))
            delivery_context: dict[str, Any] = route_context(msg.context)
            if channel is None:
                logger.warning(
                    "webhook deliver: no operator channel (role=%s webhook=%s)",
                    self.config.role, msg.context.get("webhook_name"))
        elif msg.channel == GUEST_CHANNEL:
            # A friend's summons in a group: the reply goes out through the
            # Telegram transport, whose ``guest_finish`` and ``turn_finished``
            # route by the bot the context names.
            from channels.telegram_transport import telegram_transport
            channel = telegram_transport(self._channel_manager)
            delivery_context = msg.context
        else:
            channel = (self._channel_manager.get(msg.channel)
                       if msg.channel else None)
            delivery_context = msg.context

        # #1621: an ordinary Telegram turn sends its final text to its own
        # chat, so its scope carries that chat and the event that says the
        # reply is out; a protected call's approval card for the same chat is
        # then posted after the reply (``authz_grants``), the model's words
        # above it. A turn whose final text goes elsewhere carries neither,
        # and its cards are posted at the call: a webhook fire delivered to
        # the operator and a friend's summons are not on this channel, an
        # operator's summons in a group answers in that group's message, and
        # what the agent answers to a line of Casa's own goes nowhere.
        if (reply_out is not None and msg.channel == "telegram"
                and channel is not None
                and not delivery_context.get("_guest_query")
                and not is_note):
            scope.reply_chat = _reply_chat(channel, delivery_context)
            if scope.reply_chat is not None:
                scope.reply_out = reply_out

        # #1038 R2: whether this turn streams is a property of its scope — a
        # NoStream obligation registered at mint from the two facts above.
        if (
            channel is not None
            and hasattr(channel, "create_on_token")
            and scope.streaming_allowed
        ):
            on_token = channel.create_on_token(delivery_context)

        error_kind: ErrorKind | None = None
        turn_report: dict[str, Any] = {}
        try:
            try:
                text = await self._process(
                    msg, on_token=on_token, turn_report=turn_report,
                    **process_kwargs,
                )
            except Exception as exc:
                error_kind = _classify_error(exc)
                logger.error(
                    "Agent '%s' error [%s]: %s",
                    self.config.character.name,
                    error_kind.value,
                    exc,
                    exc_info=(error_kind == ErrorKind.UNKNOWN),
                )
                text = _USER_MESSAGES[error_kind]
        finally:
            _wake_turn_ended(msg.id)
            # Whatever the channel showed while the model wrote stops here,
            # on every way out of the turn — a cancellation included. The
            # reply itself is delivered below, as on a turn that never
            # streamed.
            end_stream = getattr(on_token, "end", None)
            if end_stream is not None:
                try:
                    end_stream()
                except Exception:  # noqa: BLE001 — teardown never breaks the turn
                    logger.exception("ending the reply stream failed")

        if is_note:
            # Its failure was logged above; the person is told nothing of it,
            # unless the line was a schedule's and did not run to its end.
            if msg.context.get("schedule"):
                await self._tell_schedule_outcome(msg, turn_report)
            return None

        # #650 fix (a): a trusted-ingress turn that consumed SDK retries and
        # ended in nothing but silence is a FAILED ask, not chosen silence —
        # classify it as the error it is, BEFORE the voice error-line branch
        # and the sentinel gate below, so it rides the existing classified-
        # error delivery path end to end (mapped message; plain rendering;
        # voice error frame; non-empty M4 RESPONSE for /invoke). Scoped by
        # ``trusted_user_origin`` — the server-stamped "this turn has an
        # author at ingress" fact — so doctrinally-silent background turns
        # (heartbeats, event wakes, scheduled work, setup dispatch) keep
        # their silence through any upstream congestion window.
        # #1121: a turn that stopped at its turn limit is never this silence —
        # whatever retries preceded it, it ran; Casa's own line says so below
        # (INV-TURN-014).
        # Nor is a turn the operator stopped before it wrote anything: that
        # silence is what they asked for, whatever retries preceded it.
        limit_stop = turn_report.get("limit_stop")
        if (
            error_kind is None
            and _strips_to_silence(text)
            and turn_report.get("retries")
            and msg.trusted_user_origin is not None
            and not limit_stop
            and not turn_report.get("stopped")
        ):
            last_kind = turn_report["retries"][-1]
            error_kind = (
                last_kind if isinstance(last_kind, ErrorKind)
                else ErrorKind.SDK_ERROR
            )
            logger.warning(
                "retry-tainted silence on trusted turn: role=%s channel=%s "
                "retries=%s -> surfacing %s",
                self.config.role, msg.channel,
                [k.value for k in turn_report["retries"]
                 if isinstance(k, ErrorKind)],
                error_kind.value,
            )
            text = _USER_MESSAGES[error_kind]

        # #1158 (INV-TRIG-021): a silence-forbidden fire whose silence came
        # with an SDK error result did not have "nothing to add" — it failed.
        # It reports the error, which is then its one message. Every other
        # turn kind keeps today's handling of a returned error result.
        if (
            error_kind is None
            and scope.silence_forbidden
            and _strips_to_silence(text)
            and turn_report.get("error_result")
        ):
            error_kind = ErrorKind.SDK_ERROR
            logger.warning(
                "silence-forbidden fire ended in an error result: role=%s "
                "webhook=%s subtype=%s -> surfacing %s", self.config.role,
                msg.context.get("webhook_name"), turn_report["error_result"],
                error_kind.value)
            text = _USER_MESSAGES[error_kind]

        # Deliver the response via the channel.
        # For voice (or any channel that supplies emit_error_line), prefer
        # the persona-voice error pipeline on error paths. Otherwise fall
        # through to the existing text-based send_response / send flow.
        if error_kind is not None and channel is not None \
                and hasattr(channel, "emit_error_line"):
            try:
                handled = await channel.emit_error_line(
                    error_kind.value, delivery_context, self.config,
                )
            except Exception:
                logger.exception("emit_error_line raised; falling back to text")
                handled = False
            if handled:
                text = ""  # suppress normal text delivery below

        # Silence sentinel suppression — applies to ALL message types.
        #
        # Origin contract (spec 2026-04-28 §3.2 B.2): the agent's tokens
        # for SCHEDULED turns are buffered by Fix B.1, so the prompt can
        # signal "do not send" via the literal sentinel `<silent/>` or
        # by producing only whitespace. Strict, exact-match-after-strip
        # — substring matches are rejected by design (prompt produces
        # `<silent/>` followed by recanting text → send the whole thing).
        #
        # G-3 (v0.33.0, exploration2): the suppression was originally
        # scoped to `msg.type == MessageType.SCHEDULED`. The assistant's outer
        # USER-driven turn after a configurator engagement (cid
        # `dcc3c30b` 2026-05-01) accidentally absorbed the heartbeat
        # trigger's `<silent/>` doctrine via mid-engagement Read of
        # triggers.yaml and then emitted the bare sentinel as her own
        # noop on the user DM, where this gate didn't fire. Lifting the
        # SCHEDULED-only condition makes the behavior consistent: any
        # turn whose entire output strips to `<silent/>` (or to
        # whitespace) is a no-op, regardless of channel-trigger source.
        # The cost of false suppression is zero in practice (no model
        # legitimately emits the literal sentinel string to a user); the
        # cost of operator-visible literal `<silent/>` used to be
        # real-but-small, and #666 (INV-TURN-009) has now paid it: the
        # token stream holds a cumulative that is nothing but sentinels
        # and whitespace, so this gate no longer runs behind a sentinel
        # the channel has already posted. On a chosen-silence turn that
        # posted message was permanent — this gate empties `text`,
        # delivery is skipped, and `turn_finished` only releases the
        # typing lease, so nothing ever superseded it.
        # A turn is silence when it strips to nothing, or to nothing but
        # one-or-more `<silent/>` sentinels and surrounding whitespace
        # (so a buffered model that emits the sentinel on its own line, or
        # repeats it, is still suppressed). Residual PROSE after a sentinel
        # is still sent — the G-3 recant contract: a model that emits
        # `<silent/>` and then a real message must not have it swallowed.
        # The predicate lives in output_boundary (#1038 R2): the final-reply
        # admission tests it on the UNANNOTATED text, so a silent turn is
        # never turned into a visible line, and the #650 reclassification
        # above uses the same definition.
        # #1075 (operator ruling): on a BUFFERED turn whose LAST message is a
        # closing sentinel after earlier text, admission also reads the turn
        # report — silent after a confirmed send, otherwise the earlier text
        # without the tag. A single message with prose after its sentinel is
        # still delivered whole, and a streaming turn is judged as before.

        # #1038: admission. The model's final text passes through the turn's
        # scope — obligations applied against the evidence the turn gathered,
        # nothing withheld beyond the two ruled cases: #1075's closing silence
        # and #1252's words after a call waiting on the operator's approval —
        # and the channel receives the ``Admitted`` value,
        # never a bare string. A classified-error reply is Casa's own text.
        # An admission that is ``suppressed`` (closing silence) empties the
        # text, and delivery below is skipped exactly as before.
        # #1121: one WARNING per limit stop — logged BEFORE any fallible
        # delivery — and where Casa's one line of its own goes (INV-TURN-014).
        limit_route: str | None = None
        if limit_stop:
            limit_route = (self._limit_line_route(
                               msg, channel, is_narration,
                               delivers_to_operator=scope.delivers_to_operator)
                           if error_kind is None else None)
            logger.warning(
                "turn limit reached: role=%s channel=%s turns=%s line=%s",
                self.config.role, msg.channel or "-",
                limit_stop.get("turns"), limit_route or "none",
            )
        if msg.channel == "voice":
            # Read by the voice transport off the RESPONSE (its context is this
            # dict). Written on every voice turn, so a caller-supplied value
            # never survives into a healthy turn's response.
            msg.context["_turn_limit_stop"] = limit_route == "voice"

        admitted: Admitted | None = None
        if text:
            admitted = (scope.admit(IntentKind.FINAL_REPLY, text,
                                    report=turn_report)
                        if error_kind is None else casa_text(text))
            text = "" if admitted.suppressed else admitted

        # #1158 (INV-TRIG-021): a `deliver: operator_always` fire owes exactly
        # one operator message. A reply admission left empty — the sentinel,
        # whitespace, or no text at all — is replaced by Casa's fallback line,
        # sent below as its own send. An error reply or the limit-stop line is
        # already that one message, so neither adds the fallback: a classified
        # error is non-empty text here, and the limit line takes precedence
        # where both are sent.
        silence_owed = scope.silence_forbidden and not text

        # §3.10 notice: while plugin-health holds a blocking issue affecting
        # this agent's role, prepend a one-line notice to a user-visible reply.
        # Suppression of repeats lives entirely in plugin_health.pending_notice
        # (#551) — see _maybe_prepend_health_notice for why it cannot live here.
        # A channel that never delivers its final text out-of-band (voice:
        # `send()` is a documented no-op; the reply reaches the user only via
        # the token stream, which has already flushed) must not receive the
        # notice — and must not consume its cooldown — so it is not consulted
        # at all; a channel that can actually show it renders it (Sol/Terra
        # diff r1).
        # #1142: never on a `deliver: operator` webhook fire — an untrusted
        # turn; the helper itself does not exclude those.
        # A turn the agent's bot was summoned to in a group it is not a
        # member of delivers its final text into that group's one inline
        # message (the channel's ``guest_finish``); Casa's own lines — this
        # notice among them — go to the DM as their own sends.
        # A friend's summons (the guest channel) is a public reply with no
        # DM behind it: the notice is neither shown nor consulted, so its
        # cooldown is left for a turn that can show it. A guest-channel turn
        # always ends in ``guest_finish``, its reply bound or not: one whose
        # reply is gone is refused there, never sent to the group's chat id.
        guest = msg.channel == GUEST_CHANNEL or (
            bool(delivery_context.get("_guest_query"))
            and hasattr(channel, "guest_finish"))
        if (
            text and channel is not None
            and getattr(channel, "delivers_final_text", True)
            and not scope.delivers_to_operator
            and msg.channel != GUEST_CHANNEL
        ):
            noticed, health_notice = await self._maybe_prepend_health_notice(text)
            # The notice is prepended OUTSIDE the admitted text (outermost, as
            # today); the admission — its provenance and annotations — is
            # carried over the re-rendered body. The group receives the
            # model's text only: a summoned turn sends the notice to the DM
            # below, once the text has landed.
            if not guest and noticed is not text and admitted is not None:
                text = admitted.with_text(noticed)
        else:
            health_notice = None

        if text and channel is not None:
            # A genuine agent response (error_kind is None) goes through
            # send_response, error and system text through send(); on
            # Telegram both go out as rich messages. A streamed turn ends the
            # same way: what the channel showed while the model wrote was
            # ended above, and the reply is one ordinary send.
            outcome = None
            delivered = False
            try:
                if guest and error_kind is None and turn_report.get("private"):
                    # His summons, answered by a turn that also took in a
                    # colleague's message or a helper's result: the answer
                    # may speak of what the chat he summoned from never saw,
                    # so it goes to his own chat with the agent, and that
                    # chat's one message says where it is. An answer that
                    # did not reach him is not announced there: the message
                    # gets the line of a turn that failed.
                    try:
                        outcome = await channel.send_response(
                            text, delivery_context)
                    finally:
                        landed = (outcome is DeliveryOutcome.DELIVERED or bool(
                            delivery_context.get("_delivery_head_sent")))
                        await channel.guest_finish(
                            casa_text(GUEST_ANSWERED_IN_CHAT),
                            None if landed else ErrorKind.UNKNOWN,
                            delivery_context)
                elif guest:
                    outcome = await channel.guest_finish(
                        text, error_kind, delivery_context)
                elif error_kind is None and hasattr(channel, "send_response"):
                    outcome = await channel.send_response(text, delivery_context)
                else:
                    outcome = await channel.send(text, delivery_context)
                delivered = (
                    outcome is DeliveryOutcome.DELIVERED
                    or bool(delivery_context.get("_delivery_head_sent"))
                )
            except BaseException as _delivery_exc:
                # #349, preserved through #551's rework and NARROWED by #556: a
                # delivery that raised having shown NOTHING releases the
                # cooldown, so the notice is offered again on the very next
                # turn. A delivery whose HEAD landed and whose tail then raised
                # has already displayed the notice — releasing there would nag
                # the operator about something they just read. The stamp is the
                # only carrier of that fact, because a raising call returns no
                # outcome at all.
                if (health_notice is not None
                        and not delivery_context.get("_delivery_head_sent")):
                    import plugin_health
                    plugin_health.forget_notice(
                        self.config.role, health_notice)
                # #701: the same head-sent rule decides the durable
                # announcement. A reply whose HEAD reached the transport HAS
                # announced the delegation, whatever happened to its tail, so
                # the obligation is discharged before the exception continues
                # on its way. A raise before the head discharges nothing and
                # the next boot announces again.
                if delivery_context.get("_delivery_head_sent"):
                    await self._ack_delivery(msg, error_kind)
                # #1121: the model's delivery failing does not unsay the stop —
                # Casa's line is still attempted (never on a cancellation).
                if (limit_route in ("chat", "operator")
                        and isinstance(_delivery_exc, Exception)):
                    await self._send_limit_line(
                        msg, channel, limit_route, is_narration)
                raise
            # #556: a NORMAL return is not a reliable positive either — every
            # delivery method returns normally when the PTB app is absent,
            # having made zero Bot API calls. Only a proven negative releases;
            # UNKNOWN (a channel not on the contract, returning None) keeps
            # today's behavior, explicitly rather than by omission.
            if (health_notice is not None
                    and outcome is DeliveryOutcome.NOT_DELIVERED):
                import plugin_health
                plugin_health.forget_notice(self.config.role, health_notice)
            if delivered:
                await self._ack_delivery(msg, error_kind)
            if guest and health_notice is not None and delivered:
                # The notice as its own send to the DM, after the group's
                # text; a send that proves it was not shown releases it, as
                # the ordinary path does.
                try:
                    shown = await channel.send(casa_text(health_notice),
                                               delivery_context)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.exception("health notice send failed (role=%s)",
                                     self.config.role)
                    shown = DeliveryOutcome.NOT_DELIVERED
                if shown is DeliveryOutcome.NOT_DELIVERED:
                    import plugin_health
                    plugin_health.forget_notice(self.config.role, health_notice)
        elif channel is not None:
            # L7 (v0.52.0): a turn that strips to empty / `<silent/>` never
            # calls send()/send_response(), so give the channel a chance to
            # tear down per-turn state (e.g. the Telegram typing indicator).
            # hasattr-guarded so channels without the hook are unaffected;
            # teardown must never break the turn.
            if hasattr(channel, "turn_finished"):
                try:
                    await channel.turn_finished(delivery_context)
                except Exception:  # noqa: BLE001
                    logger.exception("channel.turn_finished failed")
            # #1079: a CLEAN CHOSEN SILENCE is the resident's complete answer
            # to a durable announcement, so it discharges the obligation —
            # after teardown, so a cancel there still retains. Clean means:
            # the model emitted the sentinel (admission's fact — an empty text
            # is not a choice); the turn did not fail (a narration turn has no
            # `trusted_user_origin`, so #650 never turns a retry-tainted
            # silence into an error here — the consumed retries are read
            # directly, and a report without them retains); and every piece
            # of model-authored content the turn committed to the operator
            # was confirmed delivered.
            # #1121: a turn cut at its turn limit did not choose its silence —
            # a narration whose only delivered output is Casa's line keeps its
            # announcement owed.
            if (
                admitted is not None
                and admitted.suppressed
                and admitted.chosen_silence
                and error_kind is None
                and turn_report.get("retries") == []
                and scope.operator_sends_delivered
                and not limit_stop
                # an agent's greeting in its own chat is acknowledged only by
                # a reply that reached Telegram: silence opens nothing
                and msg.context.get("synthetic") != "chat_opening"
            ):
                await self._ack_delivery(msg, error_kind)

        # #1121: Casa's one line for a limit stop, as its OWN send — never
        # merged into the model's admitted text, so whatever admission decided
        # about that text (#1075 included) the line is delivered, and it never
        # acknowledges a durable announcement.
        if limit_route in ("chat", "operator"):
            await self._send_limit_line(msg, channel, limit_route, is_narration)
        elif silence_owed:
            await self._send_limit_line(
                msg, channel, "operator", is_narration,
                line=_SILENCE_FORBIDDEN_WEBHOOK.format(
                    name=str(msg.context.get("webhook_name") or "")))
        elif limit_route == "response":
            line = _limit_stop_line(
                msg, is_narration=False,
                resumable=not _is_uuid_scope(str(msg.context.get("chat_id", ""))))
            text = f"{text}\n\n{line}" if text else line

        if not text and error_kind is None and msg.type != MessageType.REQUEST:
            return None
        # M4 (v0.53.0): REQUEST turns must ALWAYS return a RESPONSE (possibly
        # empty-content). Voice SSE/WS (channels/voice/channel.py) and /invoke
        # (casa_core.py) block on bus.request(timeout=300); a None return here
        # would leave their pending future unresolved for the full window.
        # Channel delivery of the empty text was already suppressed above
        # (send()/send_response() are skipped, turn_finished() torn down).
        # Note: the delegation-synthesis path rebinds ``msg`` to REQUEST, so an
        # empty delegation turn now returns an empty RESPONSE too — but
        # bus._dispatch keys off the ORIGINAL message (a NOTIFICATION with no
        # pending future), so that RESPONSE is simply ignored.

        return BusMessage(
            type=MessageType.RESPONSE,
            source=self.config.role,
            target=msg.source,
            content=text or "",
            reply_to=msg.id,
            channel=msg.channel,
            context=msg.context,
        )

    async def _tell_schedule_outcome(self, msg: BusMessage, report: dict[str, Any]) -> None:
        """The one place a schedule's line that did not run to its end is
        told, once: by what ``_process`` reported in ``report["schedule"]``.
        A turn that ended with a result the pool took as a success, one he
        stopped, and one cut by Casa stopping tell nothing; a line that found
        no main or no pooled session did not run; anything else, a missing
        outcome included, did not finish."""
        outcome = report.get("schedule", "failed")
        if outcome in ("ran", "stopped", "shutdown"):
            return
        schedule = msg.context.get("schedule")
        name = role_tree.display_name(self.config)
        if outcome in ("no_main", "no_pool"):
            line = f'Schedule "{schedule}" did not run: {name} could not be reached.'
        else:
            line = f'Schedule "{schedule}" did not finish: {name} hit an error.'
        logger.warning("schedule %s: its line for %s ended %s", schedule,
                       self.config.role, outcome)
        import tools
        await tools.tell_casa_notice(line, str(msg.context.get("schedule_owner") or ""))

    async def _ack_delivery(
        self, msg: BusMessage, error_kind: Any = None,
    ) -> None:
        """#701: discharge a durable announcement obligation, once, on DELIVERY.

        Called only where the channel has reported that output reached the
        transport (`DeliveryOutcome.DELIVERED`, or a head that landed before a
        later page raised) — the same seam #556 already uses, and for the same
        reason: a NORMAL return proves nothing, because every delivery method
        returns normally when the PTB app is absent, having made zero Bot API
        calls — or (#1079) where the turn ended in a clean chosen silence: the
        sentinel, no error, no consumed retry, and everything the turn
        committed to the operator confirmed delivered. That silence is the
        resident's answer to the announcement, not a lost one.

        Two refusals, both in the retain direction:

        * ``error_kind is not None`` — the text that reached the transport is
          the generic turn-failure reply, not the delegation's narration. The
          operator was told something went wrong; they were not told what their
          delegation did. That obligation is still owed.
        * the callback raising — a failed durable acknowledgement leaves the
          marker set, so the announcement is repeated at the next boot rather
          than silently dropped. Logged without any payload text.

        Not acknowledging is always the safe direction: it costs one duplicate
        announcement, never a lost one.
        """
        ack = msg.on_delivery
        if ack is None or error_kind is not None:
            return
        msg.on_delivery = None          # exactly once per message
        try:
            await ack()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — never render persistence content
            logger.error(
                "delivery acknowledgement failed for role=%s — the "
                "announcement stays owed", self.config.role,
            )

    def _limit_line_route(
        self, msg: BusMessage, channel: Any, is_narration: bool,
        delivers_to_operator: bool = False,
    ) -> str:
        """#1121: where a limit stop's line goes. The discriminator is the
        server-stamped origin route, never the message type — an untrusted
        webhook turn dispatches as SCHEDULED like Casa's own schedule.

        ``log``: an untrusted webhook turn — no user to tell, WARNING only —
        unless its route declares ``deliver: operator`` (#1142): that fire's
        line goes to the operator, or the stop would be the silent loss the
        opt-in exists to close; and a friend's summons on the guest channel,
        whose group gets the text the run produced and nothing of Casa's.
        ``chat``: the turn's own Telegram chat. ``operator``: the operator's
        Telegram chat, taken explicitly, for a Casa-started turn that ran on no
        Telegram chat (a voice- or webhook-origin narration, a schedule
        declared on another channel). ``response``: the trusted `/invoke` body.
        ``voice``: spoken by the transport after the held tail."""
        route = (msg.context or {}).get("_origin_route")
        if route == "webhook_trigger":
            return "operator" if delivers_to_operator else "log"
        if msg.channel == GUEST_CHANNEL:
            return "log"
        if is_narration:
            return ("chat" if msg.channel == "telegram" and channel is not None
                    else "operator")
        if route == "invoke":
            return "response"
        if msg.channel == "voice" and msg.type == MessageType.REQUEST:
            return "voice"
        if msg.channel == "telegram" and channel is not None:
            return "chat"
        return "operator"

    async def _send_limit_line(
        self, msg: BusMessage, channel: Any, route: str, is_narration: bool,
        *, line: str | None = None,
    ) -> None:
        """#1121: deliver the limit-stop line as Casa's own send. Best-effort:
        the turn has already ended, so a failure is logged, never raised —
        and the send carries its own context, so its delivery is never read
        as the turn's (no announcement is acknowledged by it).

        #1158: *line* overrides the wording — the silence-forbidden fallback
        rides the same operator send, with the same guarantees."""
        if route == "chat":
            target, ctx = channel, dict(msg.context)
            resumable = _is_chat_id(ctx.get("chat_id"))
        else:
            # Casa's own notice to the operator: sent through Casa's endpoint
            # to the operator's chat, ready or not (an unready endpoint
            # reports it not delivered, as any send of it would).
            from channels.telegram_transport import telegram_transport
            transport = telegram_transport(self._channel_manager)
            target, op = None, None
            if transport is not None:
                try:
                    target = transport.casa_endpoint()
                except RuntimeError:  # a transport with no Casa endpoint
                    target = None
                op = transport.operator_user_id()
            ctx = {"chat_id": op} if op is not None else {}
            resumable = False
        what = "turn limit line" if line is None else "casa fallback line"
        if line is None:
            line = _limit_stop_line(msg, is_narration=is_narration,
                                    resumable=resumable)
        if target is None:
            logger.warning(
                "%s not delivered: no telegram channel "
                "(role=%s channel=%s)", what, self.config.role,
                msg.channel or "-")
            return
        try:
            outcome = await target.send(casa_text(line), ctx)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("%s send failed (role=%s)", what,
                             self.config.role)
            return
        if outcome is DeliveryOutcome.NOT_DELIVERED:
            logger.warning("%s not delivered (role=%s channel=%s)", what,
                           self.config.role, msg.channel or "-")

    def _synthesize_delegation_turn(self, msg: BusMessage) -> BusMessage:
        """Convert a NOTIFICATION+DelegationComplete into a REQUEST turn
        whose content is a synth prompt for the delegating resident."""
        complete = msg.content
        assert isinstance(complete, DelegationComplete)
        # the id in full: it is what ``delegate_to_agent`` takes as
        # ``follow_up_to`` (#1805)
        delegation_id = complete.delegation_id

        origin = complete.origin or {}
        user_text = origin.get("user_text", "")

        if complete.status == "ok" and not complete.result_available:
            # #701/#688: a replay of work that really did succeed whose notice
            # does not carry an answer. There is nothing to quote and
            # `complete.text` is empty — narrating that as the answer would
            # report an empty answer as the specialist's.
            #
            # #688 narrowed which notices reach here without narrowing the
            # branch. A replayed DELEGATION whose row retained its answer now
            # carries it and takes the ordinary success branch below; what
            # still arrives here is a delegation row that retained none (a
            # legacy row, an orphan conversion). So the branch stays, and only
            # its delegation-specific promise had to go.
            #
            # #766: the wording is timing- and storage-NEUTRAL: it says only
            # that this NOTICE does not carry the answer.
            #
            # #1084: the replay statement is added only on a flagged notice,
            # which only the BOOT replay of a delegation builds, of an outcome
            # still owed when the boot began. It says the outcome was reached
            # before a Casa restart, never that it finished DURING one, and
            # makes no claim about what was stored. A live notice is never
            # flagged.
            body = (
                f"[System notification: your delegation to {complete.agent} "
                f"(id {delegation_id}) finished, and this recovery notice does not "
                "carry its answer]\n\n"
            )
            if complete.replayed_after_restart:
                body += _replay_statement(_REPLAY_OUTCOME_NOTICE, complete)
            body += (
                "The work finished. This notice carries the outcome only, not "
                "the result text. Tell the user it completed, and offer to run "
                "it again if they want the detail — do NOT promise to look the "
                "answer up, because this notice is all there is.\n"
            )
        elif complete.status == "ok":
            body = (
                f"[System notification: your delegation to {complete.agent} "
                f"(id {delegation_id}) has returned with status=ok]\n\n"
            )
            if complete.replayed_after_restart:
                # #926: a boot replay of a retained answer is otherwise
                # byte-identical to the live announcement, and a resident that
                # read it as a duplicate narrated a fragment whose delivery
                # discharged the whole answer (INV-JOB-010/015 are content
                # blind by design, and stay so). Only what the resident is
                # TOLD changes; the statement is the one difference between
                # the two prompts (INV-JOB-016). #1084: the recorded time is
                # folded into that one statement, never a separate line.
                body += _replay_statement(_REPLAY_REANNOUNCEMENT, complete)
            body += f"Result text from {complete.agent}:\n{complete.text}\n"
            if complete.closing_message:
                # the cap cut the result's end away: the delegate's closing
                # message follows whole, under Casa's marker line
                body += f"\n{CLOSING_MARKER}\n{complete.closing_message}\n"
        elif complete.kind == "restart_orphan":
            body = (
                f"[System notification: your delegation to {complete.agent} "
                f"(id {delegation_id}) was orphaned by a Casa restart]\n\n"
            )
            if complete.replayed_after_restart:
                body += _replay_statement(
                    _REPLAY_ORPHAN_NOTICE, complete, orphan=True)
            body += (
                "I lost track of this delegation during a Casa restart. "
                "Tell the user and offer to retry.\n"
            )
        else:
            body = (
                f"[System notification: your delegation to {complete.agent} "
                f"(id {delegation_id}) has returned with status=error]\n\n"
            )
            if complete.replayed_after_restart:
                # #1084: a failure replayed at boot otherwise reads exactly
                # like one that just happened.
                body += _replay_statement(_REPLAY_OUTCOME_NOTICE, complete)
            body += (
                f"Delegation failed ({complete.kind or 'unknown'}): "
                f"{complete.message}\n"
            )
        try:
            from authz_grants import take_delegation_awaiting_approval
            if take_delegation_awaiting_approval(complete.delegation_id):
                body += _AWAITING_APPROVAL_NOTE.format(agent=complete.agent)
        except Exception:  # noqa: BLE001 — the note is advisory
            logger.warning("awaiting-approval note lookup failed",
                           exc_info=True)
        body += (
            f"\nThe original user question was: {user_text}\n\n"
            "Reply to the user via their original channel. Be concise.\n"
        )
        if msg.context.get("_reply_to"):
            body += REPLY_OPENING_NOTE + "\n"

        # Release A Layer 3: the notification's context carries only cid/chat_id,
        # so copy the trusted origin markers from the PERSISTED completion origin
        # into the synthesized turn — otherwise a delegating /invoke would
        # fail-close to public/restricted on resume. These keys are reserved
        # (server-set), so the persisted origin value is the trustworthy one.
        # #485: `_scheduled_delivery` joins them. A scheduled turn that
        # delegates comes back through here, and the completion context carries
        # only cid/chat_id — so without this the resumed resident turn could no
        # longer deliver what its specialist had just produced, which is the
        # motivating case (a specialist builds the invoice PDF, the resident
        # sends it). The completion origin is the persisted, server-built one.
        synth_context = dict(msg.context)
        for _marker_key in (
            "_origin_route", "_origin_clearance", "_scheduled_delivery",
            # #573: the epoch travels with the marker for the same reason the
            # marker travels — a completion resumed into a scheduled session
            # must be judged against the trigger set that ASKED for the work.
            "_scheduled_epoch",
            # #1038: the brief's resolved disclosure — the narration turn's
            # scope registers it as an InheritedNote and prepends it to
            # whatever the resident narrates, live or after a restart.
            "_inherited_note",
        ):
            if _marker_key in origin:
                synth_context[_marker_key] = origin[_marker_key]
        # The reply goes out through the bot the delegating turn was routed
        # to, as persisted on its origin, never one re-derived from the role.
        synth_context.update(carry_route(origin))

        return BusMessage(
            type=MessageType.REQUEST,
            source=msg.source,
            target=msg.target,
            content=body,
            channel=msg.channel,
            context=synth_context,
            # #701: the durable obligation this notification carries must
            # survive synthesis — `_process` only ever sees THIS message, and
            # it is the one whose delivery decides whether the obligation is
            # discharged.
            on_delivery=msg.on_delivery,
        )

    # ------------------------------------------------------------------
    # Internal processing pipeline
    # ------------------------------------------------------------------

    def _origin_for(
        self, msg: BusMessage, scope: TurnScope, *, cid: str,
        origin_question: str | None = None,
    ) -> dict:
        """The record of the turn *msg* starts: what tool handlers, hooks and
        the gates under them read about the turn they run in (``origin_var``).

        *cid* is the turn's correlation id, handed in because the ambient one
        is not always a string: the task that reads a pooled session's stream
        holds a mutable holder there, the same one for every turn.
        *origin_question* is as for :meth:`_process`.

        Every turn's record is built here, a turn nobody of Casa's started
        included (:meth:`_between_turns`, :meth:`_worker_origin`): such a
        record is the one a line of Casa's own gets, so it carries none of
        the marks of a message a person wrote."""
        user_text = str(msg.content)
        origin_snapshot = {
            "role": self.config.role,
            "channel": msg.channel,
            "chat_id": msg.context.get("chat_id", ""),
            # Bug 8 (v0.14.6): propagated through engagement.origin: the
            # operator a job's posts and protected calls are bound to.
            "user_id": msg.context.get("user_id"),
            "cid": cid,
            # #1336: no person authored this turn's text at ingress (no
            # ``trusted_user_origin`` — the same fact #650 and Task 9 read):
            # a trigger prompt, a delegation notice, an event. Computed here,
            # never copied from a context, so nothing external can set it.
            "_unauthored_opening": msg.trusted_user_origin is None,
            "user_text": (
                user_text if origin_question is None else origin_question
            ),
            # Provenance foundation (A:§1, v0.76.0): message_type/source
            # let turn_provenance() classify transport (dm vs button vs
            # other); execution_role starts equal to `role` here (a direct
            # turn) and is overwritten by _run_delegated_agent's
            # child_origin for delegated turns so the two can be compared.
            "message_type": msg.type.value,
            "source": msg.source,
            "execution_role": self.config.role,
            # Provenance foundation (Task 9/10): the real identity of the agent
            # whose turn this is — a live SpeakerProvenance dataclass (or None
            # for a config not yet bound to a persona: an executor, or a Plan-1
            # specialist before Plan 2's N1 wires its binding). This is what lets
            # a delegated turn attribute its CALLER correctly instead of having
            # no provenance to read at all. Stored as a LIVE object (never a
            # mapping) because origin_var is an in-process ContextVar — exactly
            # like the _voice_handoff_reservation object carried below. It is
            # NEVER persisted.
            "speaker_provenance": self.config.speaker_provenance,
            # #1038: the turn's output scope, a LIVE object exactly like
            # ``speaker_provenance`` above — read by tool handlers (via
            # ``_snapshot_origin``) and by the read-evidence hooks; never
            # persisted (``_NON_PERSISTABLE_ORIGIN_KEYS``).
            "turn_scope": scope,
        }
        # Reserved provenance markers (synthetic turn replay, button
        # answers) ride on msg.context when a LATER task (ask_user/button
        # broker) sets them; copy through only if actually present so a
        # normal turn's origin stays free of stray None-valued keys.
        # Release A: ``_origin_route``/``_origin_clearance`` are stamped
        # server-side at ingress (build_invoke_message / the /webhook/{name}
        # dispatch) and are RESERVED (stripped from external context), so a
        # copy here carries only the trustworthy server value into
        # ``origin_var`` — where _build_options (restricted-runtime gate),
        # the recall clearance gate, and delegation synthesis read it.
        for _marker_key in COPIED_CONTEXT_MARKERS:
            if _marker_key in msg.context:
                origin_snapshot[_marker_key] = msg.context[_marker_key]
        # A4: voice turn budget + progress sink. Set by the SSE/WS handler
        # on msg.context at ingress (channels/voice/channel.py); propagated
        # into origin ONLY for the voice channel so delegate_to_agent's
        # _prelaunch/sync-wait logic can read them off the trusted origin
        # (which survives into the delegated-turn snapshot) rather than
        # off msg.context directly.
        if msg.channel == "voice":
            if "_voice_deadline" in msg.context:
                origin_snapshot["voice_deadline"] = msg.context["_voice_deadline"]
            if "_progress_sink" in msg.context:
                origin_snapshot["_progress_sink"] = msg.context["_progress_sink"]
            transport = msg.context.get("_voice_transport")
            if transport in {"sse", "ws"}:
                origin_snapshot["voice_transport"] = transport
            route_id = msg.context.get("_voice_route_id")
            if isinstance(route_id, str) and route_id.strip():
                origin_snapshot["voice_route_id"] = route_id.strip()
            capabilities = msg.context.get("_voice_route_capabilities")
            if isinstance(capabilities, (set, frozenset, list, tuple)):
                normalized_capabilities = frozenset(
                    item for item in capabilities
                    if isinstance(item, str) and item
                )
                if normalized_capabilities:
                    origin_snapshot["voice_route_capabilities"] = (
                        normalized_capabilities
                    )
            device_id = msg.context.get("_origin_device_id")
            if isinstance(device_id, str) and device_id.strip():
                origin_snapshot["origin_device_id"] = device_id.strip()
            control_id = msg.context.get("_voice_job_control_id")
            if isinstance(control_id, str) and control_id.strip():
                origin_snapshot["voice_job_control_id"] = control_id.strip()
            # The voice channel installs this private foreground-output
            # reservation after sanitizing external context. Keep only the
            # duck-typed capability object, never a caller-supplied shape.
            offer = msg.context.get("_voice_delivery_offer")
            if isinstance(offer, dict) and offer.get("modality") in (
                    "audio", "text"):
                origin_snapshot["voice_delivery_offer"] = dict(offer)
            reservation = msg.context.get("_voice_handoff_reservation")
            if (callable(getattr(reservation, "reserve", None))
                    and callable(getattr(reservation, "release", None))
                    and callable(getattr(reservation, "commit", None))):
                origin_snapshot["_voice_handoff_reservation"] = reservation
        return origin_snapshot

    async def _process(
        self,
        msg: BusMessage,
        on_token: OnTokenCallback | None = None,
        turn_report: dict[str, Any] | None = None,
        *,
        origin_question: str | None = None,
    ) -> str | None:
        # #1160: ``origin_question`` is the question the origin records when it
        # is not this turn's own text — ``handle_message`` passes it on a turn
        # synthesized from a delegation completion, and nowhere else. ``None``
        # (every other turn) records ``str(msg.content)``; ``''`` is a real
        # value and is recorded as such, never replaced by the turn's body.
        # #650: ``turn_report`` is the retry-consumption carrier OUT of this
        # method — an optional out-param so the ``str | None`` return contract
        # (pinned by many direct callers) stays byte-identical. Written
        # unconditionally when supplied: ``retries`` (one classified ErrorKind
        # per consumed retry, both retry loops), ``resumed_sid`` and
        # ``channel_key`` (stamped by the health note below).
        report: dict[str, Any] = turn_report if turn_report is not None else {}
        report.setdefault("retries", [])
        channel_key = build_scoped_session_key(
            msg.channel,
            self.config.role,
            msg.context.get("chat_id"),
        )
        user_text = str(msg.content)
        # A line of Casa's asking the main to carry on (``ask_to_carry_on``):
        # it only ever reads a conversation that is resumed, and it never
        # takes the chat's notes.
        carry_on = (msg.context.get("synthetic") == NOTE_MARK
                    and msg.context.get("carry_on") is True)
        # A schedule's line (``schedule_line``): how it ended is reported in
        # ``report["schedule"]`` and told by ``handle_message`` alone.
        # ``"ran"`` is the pool's verdict on its finished turn; ``"stopped"``,
        # ``"shutdown"``, ``"no_main"`` and ``"no_pool"`` are set where they
        # happen; anything else (a missing value) is a failure.
        schedule = (msg.context.get("synthetic") == NOTE_MARK
                    and bool(msg.context.get("schedule")))

        # #1038: the turn's scope — minted by handle_message; a direct caller
        # of _process (tests, the setup-evidence turn) gets one minted here so
        # every turn has exactly one.
        scope = msg.context.get("_turn_scope")
        if not isinstance(scope, TurnScope):
            scope = TurnScope.mint(msg, self.config)
            msg.context["_turn_scope"] = scope

        # The origin snapshot is set into ``origin_var`` for this task (so the
        # delegate_to_agent tool handler can read the outer turn) AND handed to
        # the pool / bypass client as ``origin=`` (the warm client rewrites its
        # read-task-visible holder from it per turn — spec Q7). Same content on
        # both seams.
        origin_snapshot = self._origin_for(
            msg, scope, cid=cid_var.get(), origin_question=origin_question)
        origin_token = origin_var.set(origin_snapshot)
        # Task 14 / #199: per-turn explanation scaffolding. ``explain_draft`` is
        # populated by ``_build_options`` (projection + served memory view);
        # ``turn_state`` captures the on_message ``state`` dict of whichever
        # attempt produced the response (its ``tool_names_by_id`` are the turn's
        # tool calls). Both are read once at end-of-turn to record the
        # explanation — a store failure there never touches the user's reply.
        explain_draft: dict[str, Any] = {}
        explain_token = _explain_draft_var.set(explain_draft)
        turn_state: dict[str, Any] = {}
        turn_capture: _TurnCapture | None = None
        # A specialist conversation's session extras, decided once the turn
        # is admitted to run (inside the session gate, below).
        session_extras: Any = None
        extras_token = None
        try:
            # Resolve cwd to the agent-home (Plan 4b §5.1). Residents live at
            # /config/agent-home/<role>/; configured cwd on
            # Config stays as an override for legacy tests.
            agent_home = (
                self.config.cwd
                or f"/config/agent-home/{self.config.role}"
            )

            # A friend's summons in a group the operator allowed: one bounded
            # run on a locked-down client, outside the pool, the session
            # registry and memory. Nothing below applies to it; the finally
            # has nothing of it to close.
            if msg.channel == GUEST_CHANNEL:
                response_text = await self._guest_turn(
                    msg, origin=origin_snapshot, scope=scope,
                    user_text=user_text, report=report, turn_state=turn_state)
                return response_text

            # Task 9: build this turn's persisted user identity ONCE, from the
            # server-created typed ingress field (never free-text
            # origin/context), so the pooled ``_publish``, the bypass path, and
            # the final ``register()`` all persist the SAME identity. A turn
            # with no trusted ingress (scheduled heartbeat, webhook trigger,
            # delegation-completion synthesis, internal/test turn) has no human
            # author — it is recorded with the honest unattributed ``system``
            # identity, never a fabricated user.
            trusted = msg.trusted_user_origin
            if trusted is not None:
                user_provenance = UserProvenance.from_origin(
                    surface=trusted.surface,
                    server_origin=trusted.server_origin,
                    authenticated_user=trusted.authenticated_user,
                    user_peer=trusted.user_peer,
                )
            else:
                user_provenance = SpeakerProvenance(speaker_kind="system")

            # #1117: is this a turn Casa's own schedule fired? Read ONLY from
            # the reserved ``_scheduled_delivery`` marker — stamped by the
            # scheduler, the reminder sweep and the scheduled-ask continuation,
            # and carried into a delegation completion by the synthesizer from
            # the origin of the turn that delegated, whose ``chat_id`` keys this
            # same session; stripped from every external context. Never from
            # the message type (a completion is a REQUEST; the webhook route
            # dispatches SCHEDULED) and never from provenance (an event wake on
            # the operator's DM is ``system`` too). Persisted on the entry so
            # every save path knows the session was scheduled.
            turn_scheduled = (
                msg.channel == "telegram"
                and msg.context.get("_scheduled_delivery") is True
            )
            # What this turn captures into memory; None off a write-trusted
            # channel. The opening is captured in the admitted block below,
            # each resident message by the fold that emits it.
            # Nothing of a line Casa itself wrote into the agent's main is
            # captured: neither the line nor what the agent answers to it.
            is_note = msg.context.get("synthetic") == NOTE_MARK
            turn_capture = None if is_note else _TurnCapture.for_turn(
                role=self.config.role, msg=msg, user_text=user_text,
                origin=origin_snapshot, scheduled=turn_scheduled,
                delegated_result=origin_question is not None,
                speaker_kind=("specialist" if self._runs_specialist_session
                              else "resident"))
            capture_message = (turn_capture.message
                               if turn_capture is not None else None)
            capture_observe = (turn_capture.observe
                               if turn_capture is not None else None)
            # send_message keeps what it sent through the turn's scope. A
            # line of Casa's captures nothing of its answer, but what the
            # agent posts on purpose in it is kept.
            scope.capture_sent = (
                turn_capture.sent if turn_capture is not None
                else self._keeps_sent(msg, origin_snapshot, channel_key,
                                      scheduled=turn_scheduled))

            # Eligibility gate (spec §4, AR-6/AR-7): a pooled warm turn iff the
            # pool is enabled, the turn is not a SCHEDULED heartbeat, and it is
            # not a webhook one-shot (random-uuid chat_id). Ineligible turns —
            # and any PoolUnavailable — fall to the per-turn bypass path, which
            # reproduces today's semantics exactly (decision here → one-shot
            # ManagedSdkClient → aclose in finally).
            # A2: computed once and reused both for pool eligibility AND the
            # persisted registry scope_class (a v2 key's hashed remainder is
            # never uuid-shaped, so session_sweeper can no longer re-derive
            # this from the key — it reads scope_class off the entry instead).
            is_webhook_oneshot = (
                msg.channel == "webhook"
                and _is_uuid_scope(str(msg.context.get("chat_id", "")))
            )
            # v0.125.0 (#228): pooling is unconditional. The `sdk_client_pool`
            # kill-switch was the v0.66.0 rollback path; that insurance period
            # is long over and the pool has been the only exercised path since.
            use_pool = (
                msg.type != MessageType.SCHEDULED              # AR-6
                and not is_webhook_oneshot
            )
            # Whose main this turn belongs to, if it is a main's: the agent's
            # pooled conversation with the operator. Decided once, here; the
            # pooled attempt builds and runs the turn as that main's, and the
            # per-turn path below never does, also when it stands in for a
            # pool that could not take the turn.
            main = self._main_identity(msg, use_pool=use_pool)
            if is_note and main is None:
                # A line of Casa's is written into a main. This agent has
                # none now (the operator's chat is configured otherwise).
                # Dropped before the turn's notes are read: the chat's notes
                # wait for the next turn of the agent that owns the chat.
                logger.info("line for the main of %s dropped: it has none",
                            self.config.role)
                if schedule:
                    report["schedule"] = "no_main"
                return None

            # <current_time> rides on the per-turn query text (NOT the cached
            # system prompt) so the agent still knows the wall-clock time to
            # second precision without busting prompt caching (M27). user_text
            # itself stays raw (it also feeds origin_var + the recall query).
            # Composed via timekeeping so retention's strip_time_envelope
            # (#471) can never drift from what is actually prepended here.
            # Casa's notes for this turn — what Casa noted for the chat's
            # agent since its last turn, then (#1314) the channel's note of
            # the message this one replied to — ride in the Casa notes block
            # right after the envelope, which the readback strips with it
            # (#1317); the origin's user_text stays raw.
            notes: list[str] = []
            # On every turn of a memory role, whatever its
            # channel, every correction the session's frozen view does not
            # reflect, read in this turn's own snapshot.
            memory_note = await self._memory_note(
                channel=msg.channel, channel_key=channel_key)
            if msg.channel == "telegram":
                # The turn that opens an agent's own chat, or its new one
                # after a handle change (stamped only by the channel), on a
                # line of its own.
                opening = msg.context.get("_chat_opening")
                if opening is True:
                    notes.append(CHAT_OPENING_NOTE)
                elif opening == "moved":
                    notes.append(CHAT_MOVED_NOTE)
                # What Casa noted for the agent that owns this chat since its
                # last turn (a task it ran for someone else, and how it
                # ended), drained once, under one frame line that hands them
                # to the agent as its own memory, each line marked as Casa's.
                # A line asking the main to carry on may end without a turn,
                # so it leaves them for the next turn that runs.
                chat_lines = [] if carry_on else _drain_chat_notes(
                    msg.context.get("_tg_bot"), msg.context.get("chat_id"))
                if chat_lines:
                    notes.append("\n".join([CHAT_NOTES_FRAME, *(
                        f"{CHAT_NOTE_PREFIX}{line}" for line in chat_lines)]))
                reply_note = msg.context.get("_reply_note")
                if isinstance(reply_note, str) and reply_note.strip():
                    notes.append(reply_note)
                received = msg.context.get("_received_file")
                if isinstance(received, dict) and isinstance(received.get("note"), str):
                    notes.append(received["note"])
                # A turn the operator summoned in a group: the frame, then
                # (when the summons replied to the agent's earlier answer
                # there) what that answer said. Both are the channel's,
                # the second read only under the first's reserved marker.
                guest_chat = msg.context.get("_guest_chat")
                if isinstance(guest_chat, dict):
                    name = str(guest_chat.get("title") or "")
                    if guest_chat.get("type") in ("group", "supergroup"):
                        notes.append(GUEST_CALL_NOTE.format(title=name))
                    elif name:
                        notes.append(GUEST_CALL_NOTE_CHAT.format(name=name))
                    else:
                        notes.append(GUEST_CALL_NOTE_ELSEWHERE)
                    earlier = msg.context.get("_guest_reply_note")
                    if isinstance(earlier, str) and earlier.strip():
                        notes.append(earlier)
            if memory_note:
                notes.append(memory_note)
            turn_now = datetime.now(resolve_tz())
            prompt_text = compose_turn_preamble(turn_now, notes) + user_text
            # The per-turn path has no helper tools; a main's turn that ends
            # up there is told so in its notes. Its system prompt stays the
            # main's.
            bypass_prompt_text = prompt_text if main is None else (
                compose_turn_preamble(turn_now, [*notes, NO_HELPERS_NOTE])
                + user_text)

            # The pool decides the resume sid internally (AR-3), but the
            # ProcessError fallback below needs to know whether the failed
            # attempt was resuming. Both attempt closures record it here.
            # #526: "gen" carries the registration generation captured with
            # the SAME registry snapshot the resume decision read, so the
            # ProcessError recovery below can decline against a concurrent
            # turn that re-registered the SAME sid (which the sid guard alone
            # cannot see).
            last_resume: dict[str, str | int | None] = {"sid": None, "gen": None}

            def _record_retry(
                attempt: int, exc: Exception, delay_ms: int,
            ) -> None:
                # #650: record each consumed retry's classified kind into the
                # turn report. Recording must never break the retry itself.
                try:
                    report["retries"].append(_classify_error(exc))
                except Exception:  # noqa: BLE001
                    pass
                self._log_retry(attempt, exc, delay_ms)

            async def _attempt_pooled_turn():
                session_published = False
                turn_guard = (
                    VoiceTurnGuard.ha_direct()
                    if msg.channel == "voice"
                    and self.config.tools.voice_guard == "ha_direct"
                    else None
                )
                on_message, state = self._make_on_message(
                    on_token, turn_guard,
                    settle_evidence=(
                        msg.context.get("synthetic") != "plugin_setup"),
                    scope=scope, capture=capture_message,
                    observe=capture_observe,
                )
                turn_state["state"] = state
                # #521: keep EVERY attempt's state — a setup tool can run in
                # an attempt that then fails retryably, and the outcome
                # report must aggregate evidence across attempts.
                turn_state.setdefault("states", []).append(state)

                # What the build of this attempt's client knew that its tree
                # needs: the client id its plugins call Casa back with.
                built: dict[str, str | None] = {}

                async def _build(is_fresh, resume_sid):
                    # Recorded HERE too (not just via on_decision below) so a
                    # ProcessError raised at connect — the resume-failure
                    # class — still tells the fallback below which sid was in
                    # play. Harmless double-set: on_decision already recorded
                    # the same resume_sid a moment earlier, under the entry
                    # lock, before this cold-connect branch even runs.
                    last_resume["sid"] = resume_sid
                    options = await self._build_options(
                        channel=msg.channel, channel_key=channel_key,
                        resume_sid=resume_sid, main=main, resume_only=carry_on,
                    )
                    if main is not None and REPLAY_USER_MESSAGES_ARG not in (
                            options.extra_args or {}):
                        # A main's turn is Casa's from the echo of the message
                        # Casa wrote: a session that echoes nothing would keep
                        # every turn waiting for ever, so none is started.
                        raise RuntimeError(
                            "a main's session must echo what Casa writes")
                    if main is not None and not role_tree.all_as_caller(options.hooks):
                        # A hook that is not wrapped would judge a helper's
                        # call by whatever turn of the main is running.
                        raise RuntimeError(
                            "a main's hooks must run a helper's call as the helper's")
                    if main is not None:
                        # the id the session's plugins call Casa back with
                        import result_broker
                        built["client"] = (options.env or {}).get(
                            result_broker.ENV_CLIENT)
                    return options

                async def _publish(sid):
                    nonlocal session_published
                    if turn_capture is not None:
                        await turn_capture.name(sid)
                    await self._session_registry.register(
                        channel_key=channel_key,
                        agent=self.config.role_id,
                        sdk_session_id=sid,
                        scope_class=(
                            "webhook_oneshot" if is_webhook_oneshot else None
                        ),
                        binding_digest=self.config.binding_digest,
                        prompt_surface_digest=_armed_surface_digest() or "",
                        speaker_provenance=speaker_provenance_for_role(self.config),
                        user_provenance=user_provenance,
                        scheduled=turn_scheduled,
                    )
                    session_published = True

                result = await self._pool.turn(
                    channel_key=channel_key, channel=msg.channel,
                    prompt=prompt_text, origin=origin_snapshot,
                    cid=cid_var.get(), build_options=_build,
                    # What a Stop on this turn's draft finds it by.
                    stop_key=scope.stop_key,
                    binding_digest=self.config.binding_digest,
                    # A client built before the plugin environment last
                    # changed is replaced by the pool once nothing is in
                    # flight on it.
                    env_generation=plugin_env_conf.applied_generation(),
                    on_message=on_message,
                    # The pool's verdict that the turn ended with a result it
                    # took as a success, given before the session is published.
                    on_ran=lambda: state.update(ran=True),
                    on_success=_publish,
                    # Finding 2 (final-review): fires for EVERY turn (warm
                    # reuse included), unlike _build above which the pool
                    # skips on warm reuse — so a non-retryable failure on a
                    # warm-reuse turn still leaves last_resume["sid"]
                    # populated for the ProcessError fallback below.
                    on_decision=lambda resume_sid, is_fresh, generation: (
                        last_resume.update(sid=resume_sid, gen=generation)
                    ),
                    # A main's client is built with what makes it one; a warm
                    # client built the other way is replaced by the pool.
                    tree_factory=(functools.partial(self._main_client, main, built)
                                  if main is not None else None),
                )
                last_resume["sid"] = result.resume_sid
                # A stop was requested while this attempt ran. Its text may
                # still be complete: the request can land as the turn ends.
                state["stopped"] = result.stopped
                # In a main: a colleague's message or a helper's result
                # shared the turn that answered.
                state["private"] = result.private
                if main is not None and result.stop_ended:
                    # His Stop also ended helpers of the main: it is told
                    # which, with a line of Casa's, once this turn is over.
                    await self._note_to_main(main, role_tree.STOP_NOTE.format(
                        ended="; ".join(result.stop_ended)))
                return (
                    state["text"], result.sid, state["usage"],
                    result.resume_sid, session_published,
                    tuple(state["messages"]),
                )

            async def _attempt_bypass_turn():
                # Per-turn path (today's semantics): decision here, one-shot
                # ManagedSdkClient reusing the same turn body.
                turn_guard = (
                    VoiceTurnGuard.ha_direct()
                    if msg.channel == "voice"
                    and self.config.tools.voice_guard == "ha_direct"
                    else None
                )
                # Published before the decision and the options build, as the
                # pooled attempt does: a failure anywhere in this attempt is
                # then read against this attempt's state, never an earlier
                # attempt's.
                on_message, state = self._make_on_message(
                    on_token, turn_guard,
                    settle_evidence=(
                        msg.context.get("synthetic") != "plugin_setup"),
                    scope=scope, capture=capture_message,
                    observe=capture_observe,
                )
                turn_state["state"] = state
                turn_state.setdefault("states", []).append(state)
                existing = self._session_registry.get(channel_key)
                # #526: same no-await block as the entry snapshot (see the
                # pooled path's on_decision). #290: the retirement check
                # shares that block too — the bypass path is a full
                # resume-decision site and gets the same steer the pool
                # applies, so no path can resume a session a reset is
                # retiring.
                existing_generation = self._session_registry.generation(
                    channel_key,
                )
                _retiring = getattr(
                    self._session_registry, "retirement_pending",
                    lambda _k: False,
                )(channel_key)
                decision = _resume_decision(
                    msg.channel, existing, datetime.now(timezone.utc),
                    role_id=self.config.role_id,
                    binding_digest=self.config.binding_digest,
                    prompt_surface_digest=_armed_surface_digest(),
                )
                if _retiring:
                    decision = dataclasses.replace(
                        decision, action="new", resume_sid=None,
                        old=None, reason="retiring",
                    )
                resume_sid = (
                    decision.resume_sid if decision.action == "resume" else None
                )
                last_resume.update(sid=resume_sid, gen=existing_generation)
                if decision.action == "resume":
                    await self._session_registry.touch(channel_key)
                options = await self._build_options(
                    channel=msg.channel, channel_key=channel_key,
                    resume_sid=resume_sid, resume_only=carry_on,
                )
                # A turn that never takes a pooled client (a scheduled fire,
                # a webhook one-shot) and whose session has been quiet for
                # over an hour writes a cache nothing reads within the hour.
                if not use_pool and idle_past_cache(
                        decision.old.last_active if decision.old else None,
                        datetime.now(timezone.utc)):
                    options = dataclasses.replace(options, env={
                        **(options.env or {}), **brief_cache_env()})
                client = ManagedSdkClient(
                    options, origin_ctxvar=origin_var,
                    cid_ctxvar=cid_var,
                )
                try:
                    await client.open()
                    async with client.lock:
                        sid = await client.run_turn_locked(
                            bypass_prompt_text, origin=origin_snapshot,
                            cid=cid_var.get(), on_message=on_message,
                        )
                finally:
                    await client.aclose()
                return (state["text"], sid, state["usage"], resume_sid, False,
                        tuple(state["messages"]))

            def _failed_attempt() -> dict[str, Any]:
                # The state of the attempt that just failed: every attempt
                # publishes its own before anything of it can raise.
                return turn_state.get("state") or {}

            def _may_rerun(_exc: Exception) -> bool:
                # #1654: an attempt that has seen a tool call is not run
                # again. A rerun starts from the prompt, on a session whose
                # transcript does not show that the tool ran (or, resuming,
                # into a half-finished turn), and the model runs it twice.
                # A schedule's line whose result the pool took as a success
                # has run, whatever failed after it: it is not run again.
                failed = _failed_attempt()
                if schedule and failed.get("ran"):
                    return False
                return not failed.get("tool_names_by_id")

            # Retry transient faults (spec 5.2 §3). The pooled path may raise
            # PoolUnavailable (pool closing / entry unstable) — fall to the
            # per-turn bypass. ProcessError on a resuming attempt = the stale
            # resume class (spec 5.8): clear + retry fresh (the pool re-derives
            # a FRESH decision from the cleared registry).
            # #537: the recovery lives in a helper wrapping EACH attempt path,
            # not in a sibling except arm — a sibling arm never catches an
            # exception raised inside the PoolUnavailable handler's suite, so
            # the bypass fallback's stale-resume ProcessError used to surface
            # raw AND leave the stale sid registered. Both call sites now
            # recover identically; depth stays bounded (one clear per helper
            # call, two helper calls max).
            async def _attempt_with_stale_recovery(attempt_fn):
                try:
                    return await retry_sdk_call(
                        attempt_fn, on_retry=_record_retry,
                        may_retry=_may_rerun,
                    )
                except ApiErrorTurn as exc:
                    # #568: dropping the pool entry unbinds the CLIENT, not the
                    # CONVERSATION — the registry still names the session this
                    # turn was resuming, so the next turn on this key would
                    # resume the very conversation that was just declined, with
                    # the declined message still in it. The CLI's own refusal
                    # advice is to start a new session; make that true here.
                    # Guarded exactly like the stale-resume clear below (#349/
                    # #526): only while the entry still carries the sid this
                    # attempt resumed AND no registration has landed since, so
                    # a concurrent same-key turn's session survives.
                    # Refusal only: a transient API fault is not a reason to
                    # discard a conversation the next turn could continue.
                    if exc.kind is ErrorKind.REFUSAL and last_resume["sid"]:
                        logger.info(
                            "refused turn: clearing resumed session "
                            "channel_key=%s", channel_key,
                        )
                        await self._session_registry.clear_sdk_session(
                            channel_key, expected_sid=last_resume["sid"],
                            expected_generation=last_resume["gen"],
                        )
                    raise
                except ProcessError as exc:
                    # A stale resume is refused at connect, before any
                    # message of the turn. Once a message arrived (#1654) the
                    # exit is a fault of a turn that was running: the stored
                    # session is not cleared and the turn is not run again
                    # from blank.
                    if (last_resume["sid"] is None
                            or _failed_attempt().get("received")):
                        raise
                    if carry_on:
                        # Its retry would start the conversation afresh. The
                        # stored session is left as it is for the next turn.
                        raise _NothingToResume(
                            "its resume failed before any frame") from exc
                    # Phase 4b Bug 5: structured retry telemetry. exc.stderr
                    # is populated by Bug 4's stderr callback; truncate to a
                    # 200-char tail with newlines escaped so one log line
                    # stays scannable.
                    stderr_tail = (
                        (exc.stderr or "")[-200:].replace("\n", "\\n")
                    )
                    logger.info(
                        "sdk_retry_fresh channel_key=%s exit_code=%s "
                        "prior_sid=%s stderr_tail=%s",
                        channel_key, exc.exit_code, last_resume["sid"],
                        stderr_tail,
                    )
                    logger.warning(
                        "SDK resume failed (key=%s sid=%s); clearing and "
                        "retrying fresh", channel_key, last_resume["sid"],
                    )
                    # #349: clear only while the entry still carries the sid
                    # that FAILED — this task released its per-key lock before
                    # this arm runs, so a concurrent same-key turn may have
                    # registered a valid newer session, and the retry below
                    # should resume THAT (the pool/bypass re-derive the
                    # decision from the registry).
                    # #526: the generation guard closes the #349 residual — a
                    # concurrent turn that re-registered the SAME sid moved
                    # the generation past this attempt's snapshot, so the
                    # clear declines and that session's continuity and
                    # save-time consolidation both survive.
                    await self._session_registry.clear_sdk_session(
                        channel_key, expected_sid=last_resume["sid"],
                        expected_generation=last_resume["gen"],
                    )
                    return await retry_sdk_call(
                        attempt_fn, on_retry=_record_retry,
                        may_retry=_may_rerun,
                    )

            async def _register_session(sid: str) -> None:
                # Record *sid* as the conversation's session, for resume and
                # save. Called inside the session gate.
                if turn_capture is not None:
                    await turn_capture.name(sid)
                await self._session_registry.register(
                    channel_key=channel_key,
                    agent=self.config.role_id,
                    sdk_session_id=sid,
                    scope_class=(
                        "webhook_oneshot" if is_webhook_oneshot else None),
                    binding_digest=self.config.binding_digest,
                    prompt_surface_digest=_armed_surface_digest() or "",
                    speaker_provenance=speaker_provenance_for_role(self.config),
                    user_provenance=user_provenance,
                    scheduled=turn_scheduled,
                )

            attempt = _attempt_pooled_turn if use_pool else _attempt_bypass_turn
            # #573/#579: EVERY turn runs under the per-session write gate, and
            # holds it across BOTH the attempt (with its stale-resume recovery
            # and PoolUnavailable fallback) and the registry publish below —
            # the bypass path publishes its new sid after the attempt returns,
            # so a gate released at the end of the attempt would still let the
            # next turn resume the predecessor. #573 took this gate for
            # scheduled turns only, leaving ordinary turns to the pool entry
            # lock; that lock serializes within ONE pool, and a reload builds a
            # second pool over the same key, so two clients could resume one
            # session (#579). The order is session_write_gate -> pool entry
            # lock; inverting it deadlocks.
            async with session_write_gate(channel_key), \
                    self._armed_prompt_surface(msg.channel, main):
                # #1003: a Casa-dispatched setup turn re-checks its obligation
                # HERE — holding the per-session gate, before any client or
                # prompt — because an ordinary turn ahead of it on the same
                # gate settles the row from its tool result while it holds the
                # gate. A settled obligation is not requested again; the
                # finally's report then meets the store's settled no-op.
                if msg.context.get("synthetic") == "plugin_setup":
                    import plugin_setup_episodes as _pse
                    _episode = str(msg.context.get("setup_episode") or "")
                    if not _pse.dispatch_still_owed(_episode):
                        logger.info(
                            "setup turn skipped: obligation %s was settled "
                            "by turn evidence before it ran (role=%s)",
                            _episode, self.config.role)
                        return None
                # A line asking the main to carry on, decided here, under
                # the gate and before anything of the turn is made.
                if carry_on and not self._carry_on_due(msg.channel, channel_key):
                    return None
                # Stop was pressed on this turn's draft while it waited for
                # its session, in no pool yet: it ends here, a turn stopped
                # before it wrote anything, with no client and nothing
                # written. The mark is read here and nowhere else.
                if scope.stop_pressed:
                    logger.info("turn stopped where it waited for its session "
                                "(role=%s)", self.config.role)
                    report["stopped"] = True
                    if schedule:
                        report["schedule"] = "stopped"
                    return None
                # A specialist's conversation: this turn's session extras,
                # keyed by its session key (its pad lives as long as its
                # session).
                if self._runs_specialist_session:
                    import specialist_session
                    session_extras = specialist_session.session_env_and_pad(
                        self.config, origin_snapshot, run_id=channel_key)
                    extras_token = _session_extras_var.set(session_extras)
                # A turn that captures is registered before its first
                # capture. The opening is captured raw, before the model is
                # called.
                if turn_capture is not None:
                    await turn_capture.register(agent_home)
                    await turn_capture.opening()
                    if turn_capture.operator_key is not None:
                        origin_snapshot[MEMORY_OPENING_KEY] = \
                            turn_capture.operator_key
                try:
                    try:
                        response_text, sdk_session_id, usage, used_resume, \
                            session_published, reply_messages = \
                            await _attempt_with_stale_recovery(attempt)
                    except PoolUnavailable as _refusal:
                        # #882: a refusal that means THIS POOL IS CLOSING, once
                        # the runtime has declared its graceful stop, is not a
                        # reason to run the turn anyway. The bypass would start
                        # a fresh CLI subprocess after the stop began, on a turn
                        # nothing in the shutdown sequence bounds, whose answer
                        # is delivered onto channels that close a few steps
                        # later. Refuse instead, and refuse as silence: these
                        # turns are notifications, and the bus's cancellation
                        # arm resolves a REQUEST caller's future promptly.
                        #
                        # Both conjuncts are load-bearing. Without the stop
                        # fact, every configuration reload's closing pool would
                        # start refusing. Without the PoolClosing type, the
                        # transient "entry unstable after retry" fallback —
                        # nothing to do with shutdown — would be refused too.
                        # Scheduled turns and webhook one-shots never reach
                        # here at all (they take the bypass unconditionally,
                        # by WHAT THEY ARE), so no heartbeat, reminder or
                        # trigger can be silenced by this.
                        if (isinstance(_refusal, PoolClosing)
                                and process_stopping()):
                            logger.info(
                                "turn refused: casa is stopping "
                                "(channel=%s, type=%s)",
                                msg.channel, msg.type.value,
                            )
                            if schedule:
                                report["schedule"] = "shutdown"
                            raise asyncio.CancelledError(
                                "casa is stopping") from None
                        if schedule:
                            # A schedule's line runs in the agent's main or
                            # nowhere: the one-shot session has no helpers.
                            logger.warning(
                                "line of a schedule for %s not run: no pooled "
                                "session (%s)", self.config.role, _refusal)
                            report["schedule"] = "no_pool"
                            return None
                        # Reachable from the primary attempt OR from the recovery
                        # retry after a clear (the clear is idempotent and guarded,
                        # so falling through to the bypass — which re-derives its
                        # resume decision from the registry — is correct either way).
                        response_text, sdk_session_id, usage, used_resume, \
                            session_published, reply_messages = \
                            await _attempt_with_stale_recovery(_attempt_bypass_turn)
                except _NothingToResume as ended:
                    # A line asking the main to carry on, whose conversation
                    # turned out to start afresh: no turn, nothing kept.
                    logger.info("line asking %s to carry on ended: %s",
                                self.config.role, ended)
                    return None
                except asyncio.CancelledError:
                    raise  # a cancelled turn is not health evidence
                except Exception as exc:
                    terminal_kind = _classify_error(exc)
                    if schedule and _failed_attempt().get("ran"):
                        # The pool took the turn's result as a success before
                        # what failed after it: the line has run.
                        report["schedule"] = "ran"
                    # #1654: the attempt that failed ran a tool, so its
                    # session is kept for the conversation: the next turn
                    # resumes it and the model's transcript shows what
                    # already ran. Registered exactly as a successful turn's
                    # session is, under the same still-held gate, with the
                    # view the attempt served bound to it (a memory role
                    # resumes only a session its view record names). Only
                    # for a transient fault or a CLI exit; a refused turn's
                    # session is not one to continue. Best-effort: the
                    # original error surfaces whatever happens here.
                    kept_sid: str | None = None
                    failed = _failed_attempt()
                    if (failed.get("tool_names_by_id")
                            and failed.get("session_id")
                            and (terminal_kind in RETRY_KINDS
                                 or isinstance(exc, ProcessError))):
                        kept_sid = failed["session_id"]
                        try:
                            await _register_session(kept_sid)
                            await self._settle_memory_session(
                                channel=msg.channel, channel_key=channel_key,
                                sdk_session_id=kept_sid)
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "failed turn: session %s not kept for %s",
                                kept_sid, channel_key, exc_info=True)
                    # #650: a terminal fault on a resumed trusted turn is
                    # noted UNDER the still-held session write gate — the gate
                    # is what turn-orders health notes against the decisions
                    # that read them (seam r1) — then re-raised unchanged.
                    await self._note_resume_health(
                        msg, channel_key, last_resume["sid"], report,
                        terminal_kind=terminal_kind, final_text=None,
                        current_sid=kept_sid,
                    )
                    raise

                # #1075: the WINNING attempt's message boundaries, and how many
                # attempts ran — every attempt closure (pooled, bypass, a
                # stale-resume re-run, a pool fallback) keeps one state, and a
                # re-run is not always a consumed retry. The final-reply
                # admission reads both on a buffered turn.
                report["reply_messages"] = reply_messages
                report["attempts"] = len(turn_state.get("states") or ())
                # #1121: the WINNING attempt's limit stop. A stop is never
                # retried, so it can only be the last attempt's state; the key
                # is absent for every other turn.
                report["limit_stop"] = (
                    turn_state.get("state") or {}).get("limit_stop")
                # #1158: the WINNING attempt's returned error result, if any.
                report["error_result"] = (
                    turn_state.get("state") or {}).get("error_result")
                # The WINNING attempt was asked to stop. The CLI closes an
                # interrupted turn with an error result; that is how a stop
                # ends, not an error result for any reader.
                report["stopped"] = bool(
                    (turn_state.get("state") or {}).get("stopped"))
                if report["stopped"]:
                    report["error_result"] = None
                if schedule:
                    # The WINNING attempt's verdict: the pool's, given before
                    # anything after the result could fail.
                    report["schedule"] = (
                        "stopped" if report["stopped"]
                        else "ran" if (turn_state.get("state") or {}).get("ran")
                        else "failed")
                # The WINNING attempt's turn, in a main, also took in a
                # colleague's message or a helper's result: its reply may
                # speak of what only the person's own chat should show.
                report["private"] = bool(
                    (turn_state.get("state") or {}).get("private"))
                # #1252: the WINNING attempt's approval cut — an int (the
                # messages kept) or None. The final-reply admission reads it.
                _approval = (turn_state.get("state") or {}).get("approval_cut")
                report["approval_cut"] = (
                    _approval.cut if isinstance(_approval, ApprovalCut) else None)

                # 9. SessionRegistry — record the SDK session id for resume +
                # save. Inside the gate; see the note above.
                if sdk_session_id and not session_published:
                    await _register_session(sdk_session_id)
                # The view this turn served belongs to the session the turn
                # published, pooled or not, and that session is kept only on
                # a record bound to it; inside the same gate.
                await self._settle_memory_session(
                    channel=msg.channel, channel_key=channel_key,
                    sdk_session_id=sdk_session_id)

                # #650: return-path health note — after the registration step
                # (the published successor sid must precede the strike that
                # records it as the chain head), still under the gate. Never
                # raises.
                await self._note_resume_health(
                    msg, channel_key, last_resume["sid"], report,
                    terminal_kind=None, final_text=response_text,
                    current_sid=sdk_session_id,
                )

            # Per-turn telemetry (spec 5.2 §5.2). Microsecond cost — string
            # format + one logger.info — and runs after streaming has
            # already flushed via on_token, so it is not on the voice
            # critical path. Task 14: also carries binding provenance (when
            # this role is persona-bound) so a `turn_tokens` line can be tied
            # back to the exact role/binding/dependency set via `casactl
            # explain`/`persona diff` — omitted (None/empty) for roles with
            # no binding, which keeps the line byte-identical to pre-Task-14.
            _binding = self.config.binding
            logger.info(
                format_turn_summary(
                    self.config.role,
                    msg.channel or "-",
                    usage,
                    role_checksum=self.config.role_checksum or None,
                    binding_digest=self.config.binding_digest or None,
                    dependency_digests=(
                        _binding.dependency_digests if _binding is not None else ()
                    ),
                    effective_config_digest=(
                        _binding.effective_config_digest if _binding is not None else None
                    ),
                ),
            )

            if sdk_session_id and sdk_session_id != used_resume:
                logger.info(
                    "SDK session for '%s': %s",
                    self.config.role,
                    sdk_session_id,
                )

            # 8. Persist — capture stored the turn as it ran; the memory writer
            # classifies each event off the critical path.

            # 9. SessionRegistry publish moved up, under the #573 session write
            # gate — see the attempt block above.

            # Task 14 / #199: record this turn's provenance so an operator can
            # `casactl explain <cid>` it. Fail-safe (never raises) and off the
            # streaming path — on_token already flushed the reply above.
            await self._record_turn_explanation(
                channel=msg.channel or "-",
                turn_state=turn_state,
                explain_draft=explain_draft,
            )

            # #349: commit the memory-budget record only for a turn that
            # completed END TO END (Sol r1: an SDK success whose registry
            # persistence then raised is still a failed turn). Failed turns
            # neither advance nor reset the overrun streak; a warm-reuse pool
            # turn skipped _build_options and has nothing stashed.
            _pending_budget = explain_draft.pop("pending_budget_record", None)
            if _pending_budget is not None:
                self._budget_tracker.record(*_pending_budget)

            return response_text or None
        finally:
            if carry_on:
                # This line has run, ended early or failed: a later loss of
                # the main's work may ask it again.
                _carry_on_owed.discard(channel_key)
            if extras_token is not None:
                _session_extras_var.reset(extras_token)
            # #521: correlate a Casa-dispatched setup turn's outcome with its
            # episode — in the finally so success, a raising turn, AND a
            # cancelled one (role teardown cancels in-flight dispatches) all
            # report. Synchronous + never raises by contract. This runs
            # BEFORE `handle_message` admits, suppresses or delivers the
            # reply (#1012), so the report carries tool evidence only — never
            # a fact about what the operator received.
            self._report_setup_outcome(msg, turn_state)
            # #1046: an erase-marked turn that ends without its eraser's
            # result answers the waiting episode now (same contract).
            import plugin_erasure
            plugin_erasure.turn_ended(msg.context)
            # The turn's run is confirmed once every capture it made was
            # kept (memory/transcript_runs.py); never awaited by the turn.
            if turn_capture is not None:
                turn_capture.close()
            _explain_draft_var.reset(explain_token)
            origin_var.reset(origin_token)

    async def _guest_turn(
        self, msg: BusMessage, *, origin: dict, scope: TurnScope,
        user_text: str, report: dict[str, Any], turn_state: dict[str, Any],
    ) -> str | None:
        """A friend's summons of this specialist's bot in a group the operator
        allowed (:mod:`guest_run`): one bounded run, answered in one message.

        The run is a one-shot :class:`ManagedSdkClient` on the locked-down
        options of ``tools._build_guest_options`` — never the client pool,
        never the session registry: a guest conversation is not resumed, not
        persisted and not remembered. Its prompt is the guest projection of
        the compiled bundle (the core doctrine and the guest section; the
        plain system prompt for a specialist without a bundle) under the
        guest frame, which names who called and where. No memory view is
        served, no correction note read, nothing is captured, no chat notes
        are drained, none of a specialist conversation's session extras
        apply; the only note is what the bot answered earlier in that group,
        when the summons replied to it. Transient SDK faults retry as on any
        turn; the run, retries included, is bounded by ``GUEST_RUN_TIMEOUT_S``,
        past which it fails as a timeout with its client closed. Outside that
        window come the plugin resolution and option build before it and, on
        a timeout, the client's interrupt and drain of the cut turn (at most
        7 s) and its disconnect. The turn report is written the way the pooled
        path writes it, so admission and the limit-stop handling read one
        shape."""
        import tools as tools_mod
        from prompt_compiler import projection_for

        caller = str(msg.context.get("user_name") or "Someone")
        title = str((msg.context.get("_guest_chat") or {}).get("title") or "")
        frame = guest_run.guest_frame(caller=caller, title=title)
        bundle = self.config.compiled_prompt_bundle
        if bundle is not None:
            base = projection_for(bundle, channel=GUEST_CHANNEL,
                                  origin_route=GUEST_CHANNEL).system_prompt
        else:
            base = self.config.system_prompt
        system_prompt = f"{base}\n\n{frame}"

        resolution = await self._get_plugin_resolution()
        options = sdk_logging.with_stderr_callback(
            await asyncio.to_thread(functools.partial(
                tools_mod._build_guest_options, self.config,
                resolution=resolution, system_prompt=system_prompt)),
            engagement_id=None)

        notes: list[str] = []
        earlier = msg.context.get("_guest_reply_note")
        if isinstance(earlier, str) and earlier.strip():
            notes.append(earlier)
        prompt = compose_turn_preamble(datetime.now(resolve_tz()), notes) + user_text

        def _record_retry(attempt: int, exc: Exception, delay_ms: int) -> None:
            try:
                report["retries"].append(_classify_error(exc))
            except Exception:  # noqa: BLE001 — recording never breaks the retry
                pass
            self._log_retry(attempt, exc, delay_ms)

        async def _attempt() -> dict[str, Any]:
            on_message, state = self._make_on_message(
                None, None, settle_evidence=False, scope=scope)
            turn_state["state"] = state
            turn_state.setdefault("states", []).append(state)
            client = ManagedSdkClient(
                options, origin_ctxvar=origin_var,
                cid_ctxvar=cid_var)
            try:
                await client.open()
                async with client.lock:
                    await client.run_turn_locked(
                        prompt, origin=origin, cid=cid_var.get(),
                        on_message=on_message)
            finally:
                await client.aclose()
            return state

        async with asyncio.timeout(guest_run.GUEST_RUN_TIMEOUT_S):
            state = await retry_sdk_call(_attempt, on_retry=_record_retry)

        report["reply_messages"] = tuple(state["messages"])
        report["attempts"] = len(turn_state.get("states") or ())
        report["limit_stop"] = state.get("limit_stop")
        report["error_result"] = state.get("error_result")
        report["approval_cut"] = None
        logger.info(format_turn_summary(self.config.role, GUEST_CHANNEL, state["usage"]))
        return state["text"] or None

    def _settle_from_tool_evidence(self, tool: str, invoked_at) -> bool:
        """#1003: hand one successful plugin-tool invocation of an ordinary
        turn to the setup-obligation store, with THIS instance's resolved
        plugin binding (the artifact its session was built on — a retained
        old Agent after a failed reload still reports its old artifact).
        Returns True iff it cleared a failed obligation (#1052).
        Synchronous, fail-safe, never raises into the message handler."""
        try:
            import plugin_setup_episodes
            return plugin_setup_episodes.settle_from_tool_evidence(
                role=self.config.role, tool=tool, invoked_at=invoked_at,
                binding=self.active_plugin_binding) is True
        except Exception:  # noqa: BLE001
            logger.exception("setup-episode evidence handover failed")
            return False

    def _report_setup_outcome(self, msg: BusMessage,
                              turn_state: dict) -> None:
        """#521: feed a Casa-dispatched plugin-setup turn's tool evidence to
        ``plugin_setup_episodes.report_dispatch_outcome`` so an episode is
        never terminally consumed by a session that could not run the setup
        tool. Evidence is aggregated across every SDK attempt of this bus
        turn (``turn_state["states"]``): the union of attempted tool names,
        the subset with at least one observed NON-error result, and the union
        of init-listed tool surfaces (None when no attempt saw an init — a
        warm-reuse session replays none, availability UNKNOWN). Runs from
        ``_process``'s finally: SYNCHRONOUS, fail-safe, never raises."""
        try:
            if msg.context.get("synthetic") != "plugin_setup":
                return
            episode_id = str(msg.context.get("setup_episode") or "")
            if not episode_id:
                return
            used_ok: set[str] = set()
            attempted: set[str] = set()
            available: set[str] | None = None
            delegated_ok: set[str] = set()
            for state in turn_state.get("states") or []:
                names = state.get("tool_names_by_id") or {}
                results = state.get("tool_results") or {}
                attempted.update(n for n in names.values() if n)
                used_ok.update(
                    n for i, n in names.items()
                    if n and i in results and results[i] is not True)
                # #1010: the targets of the delegations that produced a
                # non-error result, canonicalised exactly as the ACL
                # resolves them (#433: a persona display name becomes its
                # role id), so the store compares role id with role id.
                targets = state.get("delegate_targets_by_id") or {}
                delegated_ok.update(
                    self._canonical_delegate_target(t)
                    for i, t in targets.items()
                    if t and i in results and results[i] is not True)
                tools = state.get("available_tools")
                if tools is not None:
                    available = (available or set()) | set(tools)
            import plugin_setup_episodes
            plugin_setup_episodes.report_dispatch_outcome(
                episode_id, tools_used_ok=used_ok,
                tools_attempted=attempted, available_tools=available,
                delegated_ok_targets=delegated_ok)
        except Exception:  # noqa: BLE001 — the reply is already produced
            logger.exception("setup-episode outcome report failed")

    @staticmethod
    def _canonical_delegate_target(name: str) -> str:
        """#1010: *name* as the role id the delegation ACL would resolve it
        to for the current origin (a declared delegate's display name maps
        to its role id, #433), else *name* unchanged. Deferred import: tools
        imports agent. Never raises — an unresolvable name stays itself,
        which the store then simply fails to match."""
        try:
            from tools import _canonical_delegate_target
            return _canonical_delegate_target(name, origin_var.get() or {})
        except Exception:  # noqa: BLE001
            return name

    def _stash_explanation_draft(
        self, *, projection: str, bundle, system_prompt: str, memory_view,
    ) -> None:
        """Populate this turn's ``_explain_draft_var`` with the projection,
        the prompt and the served memory view that only ``_build_options``
        observes. Reads/writes the per-turn draft dict in place; a no-op when
        no draft is bound (e.g. ``_build_options`` called directly by a unit
        test). Never raises into the options path."""
        draft = _explain_draft_var.get(None)
        if draft is None:
            return
        try:
            if bundle is not None:
                proj_obj = getattr(bundle, projection)
                draft["static_prompt_digest"] = proj_obj.digest
                draft["static_prompt_estimated_tokens"] = proj_obj.estimated_tokens
            else:
                draft["static_prompt_digest"] = ""
                draft["static_prompt_estimated_tokens"] = 0
            draft["projection"] = projection
            draft["system_prompt"] = system_prompt
            if memory_view is not None:
                # The view is one ledger, which is also its tier.
                draft["memory_tiers"] = (memory_view.ledger,)
                draft["memory_ledger"] = memory_view.ledger
                draft["memory_base_commit_no"] = memory_view.commit_no
                draft["memory_text"] = memory_view.text or None
            else:
                draft["memory_text"] = None
        except Exception:  # noqa: BLE001
            logger.debug("explanation draft stash skipped", exc_info=True)

    async def _serve_memory_view(
        self, *, channel: str, channel_key: str, resume_sid: str | None,
        resume_only: bool = False,
    ):
        """This session's frozen memory view and the resume sid to connect
        with: ``(view or None, resume_sid)``. The view is read off the event
        loop. A resumed session whose recorded view cannot be reproduced
        starts afresh: its resume pointer is dropped durably FIRST, so a
        retry of this turn or any later turn sees a session to start, never
        one to resume, and only then is the new view rendered and recorded;
        it comes back with ``resume_sid=None``. A turn that may only resume
        (*resume_only*) stops there instead, with nothing dropped, rendered
        or recorded. No store, a store or registry that fails, or a clearance
        that reads no ledger serves no view and leaves the resume as it
        was."""
        from memory import capture
        from memory import view as memory_view
        store = capture.active_store()
        if store is None or not store.available:
            return None, resume_sid
        serve = functools.partial(
            memory_view.serve, store, channel_key,
            clearance=_current_origin_clearance(channel),
            budget=self.config.memory.token_budget)
        # A new session's view is rendered as of the snapshot this turn's
        # correction note was read in, so the two describe one state of the
        # store and a correction filed in between is after the base.
        draft = _explain_draft_var.get(None)
        as_of = (draft or {}).get("memory_snapshot_commit_no")
        if draft is not None:
            draft.pop("memory_view_binding", None)
        try:
            served = await asyncio.to_thread(
                serve, resume_sid=resume_sid, as_of=as_of)
            if served.reset and resume_only:
                raise _NothingToResume("its memory view cannot be reproduced")
            if served.reset:
                await self._session_registry.clear_sdk_session(
                    channel_key, expected_sid=resume_sid)
                resume_sid = None
                served = await asyncio.to_thread(serve, as_of=as_of)
        except _NothingToResume:
            raise
        except Exception:  # noqa: BLE001 — the turn runs without memory
            # A resumed session keeps the frozen view its CLI session was
            # created with; a new one starts without a view, recorded for
            # no SDK session, so its next reconnect starts it afresh.
            logger.warning("memory view not served role=%s",
                           self.config.role, exc_info=True)
            return None, resume_sid
        if draft is not None and served.view is not None:
            # Bound to the SDK session once its id is known
            # (``_settle_memory_session``), after the turn.
            draft["memory_view_binding"] = (channel_key, served.view)
        return served.view, resume_sid

    async def _settle_memory_session(
        self, *, channel: str, channel_key: str, sdk_session_id: str | None,
    ) -> None:
        """End of every turn, inside its session gate: bind the view this turn
        served (if it served one) to the SDK session that ran the turn, then
        keep that session for its next turn — warm reuse, like a resume —
        only if a record bound to exactly it exists. One that has none (its
        view could not be recorded or bound) has its warm client released,
        so the next turn reconnects, finds no record bound to it and starts
        afresh on a current view. A store that cannot be read is not a
        verdict: the session is kept, on its own frozen view."""
        if self.config.memory.token_budget <= 0 or not sdk_session_id:
            return
        from memory import capture
        from memory import view as memory_view
        draft = _explain_draft_var.get(None)
        binding = (draft or {}).get("memory_view_binding")
        served = binding[1] if binding and binding[0] == channel_key else None
        store = capture.active_store()
        if store is None or not store.available:
            return
        try:
            kept = await asyncio.to_thread(
                memory_view.settle, store, channel_key, sdk_session_id,
                clearance=_current_origin_clearance(channel),
                budget=self.config.memory.token_budget, served=served)
        except Exception:  # noqa: BLE001 — unreadable: keep the session
            logger.warning("memory session %s not checked; kept on its own "
                           "view", channel_key, exc_info=True)
            return
        if kept:
            return
        logger.warning("memory view of session %s is not bound to it; the "
                       "session reconnects at its next turn", channel_key)
        try:
            await self._pool.close_key(channel_key)
        except Exception:  # noqa: BLE001 — the client stays; logged
            logger.warning("warm client of %s not released", channel_key,
                           exc_info=True)

    async def _memory_note(self, *, channel: str, channel_key: str) -> str:
        """This turn's correction note, read off the event loop
        in the turn's own snapshot: every correction this session's frozen
        view does not reflect. ``""`` for a role served no memory, a
        clearance that reads no ledger, or no store. The session's ledger and
        base go into the turn's explanation draft."""
        if self.config.memory.token_budget <= 0:
            return ""
        from memory import capture
        from memory import note as memory_note
        store = capture.active_store()
        if store is None or not store.available:
            return ""
        entry = self._session_registry.get(channel_key) or {}
        try:
            note = await asyncio.to_thread(
                memory_note.for_turn, store,
                clearance=_current_origin_clearance(channel),
                session_key=channel_key,
                sdk_session_id=entry.get("sdk_session_id"),
            )
        except Exception:  # noqa: BLE001 — the turn runs without the note
            logger.warning("memory correction note not read role=%s",
                           self.config.role, exc_info=True)
            return ""
        draft = _explain_draft_var.get(None)
        if draft is not None and note.ledger is not None:
            draft["memory_ledger"] = note.ledger
            draft["memory_base_commit_no"] = note.base_commit_no
            draft["memory_snapshot_commit_no"] = note.snapshot_commit_no
        return note.text

    async def _record_turn_explanation(
        self, *, channel: str, turn_state: dict, explain_draft: dict,
    ) -> None:
        """Write ONE ExplanationStore record for the turn just completed so an
        operator can ``casactl explain <cid>`` it. Fail-safe by contract: any
        error (no store bound, an unrecordable ``"-"`` cid, a store write fault)
        is swallowed at debug level — the user's reply has already been produced
        and must never be delayed or failed by this telemetry.

        F7 (whole-branch review): ``ExplanationStore.record`` does a synchronous
        file write PLUS a prune that globs+stats up to EXPLANATION_MAX_RECORDS
        entries. Running that on the event loop blocked it every turn. The
        entire record is assembled here on the loop from task-local state
        (contextvars, ``self.config``, the per-turn draft/turn_state locals —
        all immutable by the time it is built), then ONLY the blocking
        ``store.record(record)`` is handed to ``asyncio.to_thread``; a fault in
        the thread re-raises into this same fail-safe try/except and is
        swallowed, exactly as before."""
        runtime = active_runtime
        store = getattr(runtime, "explanation_store", None) if runtime else None
        if store is None:
            return
        cid = cid_var.get()
        try:
            from explanation_store import ExplanationRecord

            route = (origin_var.get(None) or {}).get("_origin_route")
            _bundle = (
                self.config.compiled_prompt_bundle
                if self.config.kind == "resident" else None
            )
            # Prefer what _build_options observed; else derive deterministically
            # (a warm-reuse pool turn skips _build_options — projection selection
            # is still deterministic from channel+route+bundle).
            projection = explain_draft.get("projection")
            static_digest = explain_draft.get("static_prompt_digest")
            static_tokens = explain_draft.get("static_prompt_estimated_tokens")
            if projection is None:
                if _bundle is not None:
                    projection = _projection_name_for_turn(channel, route)
                    proj_obj = getattr(_bundle, projection)
                    static_digest = proj_obj.digest
                    static_tokens = proj_obj.estimated_tokens
                else:
                    projection = "legacy"
                    static_digest = ""
                    static_tokens = 0
            binding = self.config.binding
            state = turn_state.get("state") or {}
            tool_calls = tuple(sorted({
                name
                for name in (state.get("tool_names_by_id") or {}).values()
                if name
            }))
            record = ExplanationRecord(
                correlation_id=cid,
                role_id=self.config.role_id,
                kind=self.config.kind or "",
                resolved_model=self.config.model,
                persona_ref=(
                    f"{binding.persona_id}@{binding.persona_version}"
                    if binding is not None else None
                ),
                role_checksum=self.config.role_checksum or "",
                binding_digest=self.config.binding_digest or None,
                dependency_digests=(
                    binding.dependency_digests if binding is not None else ()
                ),
                effective_config_digest=(
                    binding.effective_config_digest if binding is not None else None
                ),
                # Residents have no lifecycle state (a specialist-instance
                # concept); honestly None rather than fabricated.
                lifecycle_state=None,
                projection=projection,
                static_prompt_digest=static_digest or "",
                static_prompt_estimated_tokens=int(static_tokens or 0),
                memory_tiers=tuple(explain_draft.get("memory_tiers", ())),
                memory_attributions=tuple(
                    explain_draft.get("memory_attributions", ())
                ),
                tool_calls=tool_calls,
                # Denials happen inside PreToolUse hooks and are not surfaced to
                # this seam (see GH #199): recorded empty, an honest gap.
                denials=(),
                system_prompt=explain_draft.get("system_prompt"),
                memory_text=explain_draft.get("memory_text"),
                memory_ledger=explain_draft.get("memory_ledger"),
                memory_base_commit_no=explain_draft.get(
                    "memory_base_commit_no"),
            )
            # F7: the blocking write+prune runs off the event loop. `record`
            # is a fully-built immutable dataclass; nothing task-local is read
            # inside the thread.
            await asyncio.to_thread(store.record, record)
        except Exception:  # noqa: BLE001
            logger.debug(
                "explanation record skipped cid=%s", cid, exc_info=True,
            )

    @contextlib.asynccontextmanager
    async def _armed_prompt_surface(self, channel: str | None = None,
                                    main: MainIdentity | None = None):
        """Render this turn's structural surface ONCE and arm it for the whole
        turn (#1029), with the turn's read clearance as its reader, as the
        surface of *main* when the turn is that main's.

        Entered inside the same gate the resume decisions run under, so the
        decision, the options build and the registration all read one object.
        Rendering here rather than at each of those three points is the whole
        point: design round 1 reproduced both drift directions across the
        await between the decision and the options build.

        Reset on exit. Task-local anyway (a delegated child arms its own), but
        an un-reset carrier would hand a later turn on this task a surface that
        was rendered for an earlier one."""
        token = _prompt_surface_var.set(
            _render_prompt_surface(
                self.config.role, self.config.delegates, self._agent_registry,
                live_names=_live_agent_directory(),
                allowed_tools=self.config.tools.allowed,
                tool_servers=self._mcp_registry.role_surfaces(
                    self.config.mcp_server_names, role=self.config.role,
                ),
                reader=(_current_origin_clearance(channel)
                        if channel is not None else None),
                main=main, name=role_tree.display_name(self.config),
            )
        )
        try:
            yield
        finally:
            _prompt_surface_var.reset(token)

    async def _build_options(
        self, *, channel: str, channel_key: str,
        resume_sid: str | None,
        main: MainIdentity | None = None,
        resume_only: bool = False,
    ) -> ClaudeAgentOptions:
        """Assemble the connect-time ClaudeAgentOptions for one conversation
        (spec §4.3 steps 2b–6). Extracted verbatim from _process so BOTH the
        pooled path (via the pool's build_options callback) and the bypass path
        build identical options. Returns the stderr-wrapped options.

        *main* is who this conversation is when it is the role's main
        (:meth:`_main_identity`), and ``None`` for every other conversation.
        Only a main is offered the tools that start a helper and write to
        another session, accepts messages from other sessions and carries a
        name and a helper definition (:meth:`_as_main`); every other
        conversation is built with the limits all sessions have.

        With *resume_only* the build is for a turn that may only resume its
        conversation: one whose memory view cannot be reproduced is not
        started afresh, and the build raises :class:`_NothingToResume`."""
        if main is not None and main.channel_key != channel_key:
            # An identity names its session. One handed to the build of any
            # other session is a caller's mistake, never a second main.
            raise ValueError(
                f"main identity {main.name!r} does not belong to this session")
        # #349: drop any budget stash a FAILED earlier attempt of this same
        # logical turn left behind — cleared at entry (not at the stash site
        # below) because the untrusted-webhook branch returns early and would
        # otherwise carry a stale overrun into the post-success commit.
        _draft = _explain_draft_var.get(None)
        if _draft is not None:
            _draft.pop("pending_budget_record", None)
        agent_home = (
            self.config.cwd
            or f"/config/agent-home/{self.config.role}"
        )

        # Release A / Layer 1 (PRIMARY containment): an UNTRUSTED webhook turn
        # — channel=="webhook" and NOT an explicit server-stamped `invoke`
        # (fail-closed: webhook_trigger OR any missing/unknown route) — builds a
        # locked-down runtime and short-circuits the full options path (no
        # plugins, no external hooks, no Bash/fs/net, two casa-framework tools).
        # webhook_trigger turns are SCHEDULED → bypass the client pool → fresh
        # options per turn, so this branch is pool-key-neutral.
        _origin = origin_var.get(None) or {}
        _route = _origin.get("_origin_route")
        # Personality Phase A, Task 8: a resident config carries a compiled
        # per-surface prompt bundle; specialists/executors keep None and stay on
        # the legacy self.config.system_prompt path untouched.
        _bundle = (
            self.config.compiled_prompt_bundle
            if self.config.kind == "resident" else None
        )
        if channel == "webhook" and _route != "invoke":
            # An untrusted webhook origin ALWAYS takes the restricted_webhook
            # projection (persona-stripped) for a resident — never route through
            # projection_for here, which would fall back to the text surface for
            # a missing/unknown route and leak the persona to an untrusted origin.
            restricted_prompt = (
                _bundle.restricted_webhook.system_prompt
                if _bundle is not None else self.config.system_prompt
            )
            restricted = build_restricted_webhook_options(
                model=self.config.model,
                role=self.config.role,
                system_prompt=restricted_prompt,
                max_turns=_RESTRICTED_WEBHOOK_MAX_TURNS,
                agent_home=agent_home,
                resume_sid=resume_sid,
                # #1142: the turn scope's predicate, and nothing else.
                delivers_to_operator=_delivers_to_operator(_origin),
            )
            # #199: an untrusted webhook turn reads no memory — record the
            # restricted projection + its persona-stripped prompt, memory empty.
            self._stash_explanation_draft(
                projection="restricted_webhook", bundle=_bundle,
                system_prompt=restricted_prompt, memory_view=None,
            )
            return sdk_logging.with_stderr_callback(restricted, engagement_id=None)

        # 2b. Memory: the session's frozen view of its ledger,
        # built locally with no model call, on a fresh or cold connect only
        # (a warm turn keeps the client this built). A resumed session's view
        # is rendered again from its recorded base; one that cannot be
        # reproduced starts the session afresh, once.
        memory_view = None
        if self.config.memory.token_budget > 0:
            memory_view, resume_sid = await self._serve_memory_view(
                channel=channel, channel_key=channel_key,
                resume_sid=resume_sid, resume_only=resume_only,
            )
        memory_block = memory_view.text if memory_view is not None else ""

        if memory_block:
            # #349: recorded at end-of-turn, not here — `_build_options` runs
            # once per SDK ATTEMPT (retry_sdk_call), and recording per attempt
            # advanced the consecutive-overrun streak N times for one logical
            # turn. Stash into the per-turn draft; `_process` commits exactly
            # one record just before its successful return. When no draft is
            # bound (a unit test calling this method directly), record now.
            budget_record = (
                f"{channel_key}-{self.config.role}",
                estimate_tokens(memory_block),
                self.config.memory.token_budget,
            )
            if _draft is not None:
                _draft["pending_budget_record"] = budget_record
            else:
                self._budget_tracker.record(*budget_record)

        if self._runs_specialist_session:
            return await self._build_specialist_session_options(
                channel=channel, channel_key=channel_key,
                resume_sid=resume_sid, memory_view=memory_view, main=main)

        # 3. System prompt. For a resident, the base is the immutable compiled
        # projection selected for this surface (text/voice), with the memory
        # block in its one slot between the persona and the role doctrine
        # (outside the projection's digest and ceilings); specialists and
        # executors keep the legacy composed self.config.system_prompt, with
        # the block at its head.
        if _bundle is not None:
            from prompt_compiler import projection_for
            base_system_prompt = projection_for(
                _bundle, channel=channel, origin_route=_route,
                memory=memory_block,
            ).system_prompt
        elif memory_block:
            base_system_prompt = (
                f"{memory_block}\n\n{self.config.system_prompt}")
        else:
            base_system_prompt = self.config.system_prompt
        system_parts = [base_system_prompt]
        system_parts.append(_channel_context_block(channel))
        # <delegates> block — renders cfg.delegates with display names.
        # #436: names come from the LIVE role map, not this agent's
        # construction-time registry, so a per-role reload that renamed a
        # delegate cannot leave this agent advertising a name delegation
        # would refuse.
        # #1029: splice THIS TURN's already-rendered structural surface —
        # never re-render here. The resume decision gated on that surface's
        # digest, and the registration below stores it; a second render at this
        # point can disagree with both (a reload landing during the awaited
        # memory load above is enough, reproduced by both design reviewers), so
        # the session would be created carrying a prompt whose digest is
        # recorded as something else and retired again next turn.
        surface = _carried_prompt_surface(
            self.config.role, self.config.delegates, self._agent_registry,
            live_names=_live_agent_directory(),
            allowed_tools=self.config.tools.allowed,
            main=main, name=role_tree.display_name(self.config),
        )
        if surface.delegates:
            system_parts.append("\n" + surface.delegates)
        # A main is told, last, how to work with its helpers and colleagues.
        # Whenever the turn's surface is a main's, also when the per-turn path
        # builds the main's session as no main's: the session is registered
        # with that surface's digest, a later turn resumes it, and a resumed
        # session keeps the prompt it was created with.
        if surface.main:
            system_parts.append("\n" + surface.main)
        # NOTE: <current_time> is intentionally NOT part of the system prompt —
        # a per-second timestamp in the cached prefix would invalidate Anthropic
        # prompt caching for the whole conversation every turn (see M27). It
        # rides on the per-turn query text (built in _process).
        system_prompt = "\n".join(system_parts)

        # #199: stash the projection + assembled prompt + served view for
        # this turn's explanation record. A resident's projection name is derived
        # in lockstep with the projection_for selection above; a
        # specialist/executor (no bundle) records the honest "legacy" projection.
        self._stash_explanation_draft(
            projection=(
                _projection_name_for_turn(channel, _route)
                if _bundle is not None else "legacy"
            ),
            bundle=_bundle, system_prompt=system_prompt,
            memory_view=memory_view,
        )

        # 4. Hooks — resolved from hooks.yaml at load time by agent_loader.
        #    I-2 (v0.69.8): always inject the agent-home settings.json
        #    self-grant guard — a code-side security invariant that config
        #    cannot remove. Build a fresh dict so the shared _resolved_hooks
        #    isn't mutated across turns.
        from hooks import agent_home_settings_guard_matcher
        hooks = dict(self._resolved_hooks)
        # #403: residents carry the trigger-file guard too. A resident with
        # broad Bash (the shipped assistant has it) writing its OWN
        # triggers.yaml is the same lost-update shape as the configurator's —
        # its reminder tools write that file from Casa's loop, and a shell
        # redirect from the CLI child cannot be serialized against them. Both
        # paths lead to config_trigger_upsert / set_reminder instead.
        # #610: and its own response_shape.yaml, which is read and rendered
        # into the composed fallback prompt that a bundle-bound resident is
        # never served — every resident is, from first boot. A shell redirect
        # from the CLI child would otherwise be committed and reported live
        # while the prompt digest never moves.
        # #631: and its own prompts/system.md, for the same reason one file
        # over — the composed prompt it feeds is not what a bundle-bound
        # resident is served, so an edit is committed and reported live while
        # the served prompt's digest never moves.
        from hooks import (
            resident_prompt_write_guard_matcher,
            response_shape_write_guard_matcher,
            trigger_file_write_guard_matcher,
        )
        hooks["PreToolUse"] = [
            *hooks.get("PreToolUse", []),
            agent_home_settings_guard_matcher(),
            trigger_file_write_guard_matcher(),
            response_shape_write_guard_matcher(),
            resident_prompt_write_guard_matcher(),
        ]

        # Unified plugin architecture: the resolver turns this agent's
        # tier:role assignment into immutable artifact paths. Resolved
        # off-loop + cached per instance (see _get_plugin_resolution).
        resolution = await self._get_plugin_resolution()
        # INV-PLUG-008 again at each build, on a copy: a required variable the
        # plugin-env reload dropped after the snapshot published withholds the
        # plugin from this session too. The snapshot and its binding stay as
        # published until the agent is reconstructed.
        from plugin_grants import withhold_env_unresolved
        resolution, _ = await asyncio.to_thread(
            withhold_env_unresolved, resolution,
            context=f"resident:{self.config.role} session build")

        # Authorization grants (A:§3.2): APPEND the fail-closed PreToolUse authz
        # matcher for this role's PROTECTED plugin tools, preserving the
        # settings guard already in hooks["PreToolUse"]. protected_map derives
        # from the SAME resolution the options use — it supplies
        # GrantKey.artifact_id, so a mid-TTL plugin update invalidates grants.
        # Only appended when the role actually has protected tools (an authz
        # matcher with matcher=None routes EVERY tool call, so skip the no-op).
        from authz_grants import (
            AuthzDeps, CHALLENGES, GRANTS, make_resident_authz_hook,
        )
        from plugin_grants import protected_map
        _protected = protected_map(resolution)
        # List the protected tools' real descriptions ahead of any approval.
        tool_descriptions.schedule_fill(resolution)
        _authz_hook = None
        if _protected:
            _cm = self._channel_manager

            def _authz_deps_factory(_cm=_cm):
                from channels.telegram_transport import telegram_transport
                ch = telegram_transport(_cm) if _cm is not None else None
                if ch is None:
                    return None  # no DM reachable ⇒ unsupported-origin deny
                # Read the CURRENT loaded character name at call time (W2) — a
                # reload swaps self.config, so the next challenge names the new
                # display name; never a boot-time snapshot.
                return AuthzDeps(
                    channel=ch, grants=GRANTS, challenges=CHALLENGES,
                    display_name=self.config.character.name,
                )

            _authz_hook = make_resident_authz_hook(
                self.config.role, _protected, _authz_deps_factory)

        # #792: the plugin result contract. Every session that loads a plugin
        # carries — code-side, beside the guards above, never from a hooks
        # document — ONE composite PreToolUse admission callback (contract
        # admission → the authz decision above for a protected tool → arming
        # of capability references; one callback because the SDK dispatches
        # same-event matchers concurrently) plus the PostToolUse replacement
        # and the PostToolUseFailure housekeeping matchers. A plugin that has
        # not adopted casa.resultContract has its non-setup tools refused
        # before they run. The per-client id binds this client's hooks to the
        # environment its stdio MCP servers inherit.
        _broker_env: dict[str, str] = {}
        if resolution.plugins:
            import result_broker
            _client_id = result_broker.new_client_id()
            for _event, _matchers in result_broker.broker_matchers(
                    self.config.role, resolution, client_id=_client_id,
                    authz_hook=_authz_hook, protected=_protected,
                    main=main is not None).items():
                hooks[_event] = [*hooks.get(_event, []), *_matchers]
            _broker_env = result_broker.broker_env(
                _client_id, main=main is not None)

        # #1038 §6.2: the read-evidence matchers — PostToolUse /
        # PostToolUseFailure on ``Read`` — record into the turn's scope whether
        # an inbound file was actually opened. Always present; a role without
        # an inbox records nothing (the matcher is "Read" only, so the cost is
        # one cheap callback per read).
        for _event, _matchers in read_evidence_matchers(self.config.role).items():
            hooks[_event] = [*hooks.get(_event, []), *_matchers]

        # Skills are enabled via the `skills="all"` option below, NOT by
        # putting "Skill" in allowed_tools ((f) v0.69.9: bare "Skill" is
        # deprecated by the SDK; skills="all" auto-allows the Skill tool +
        # keeps our explicit setting_sources=["project"]). Strip any
        # config-supplied "Skill" so a runtime.yaml still listing it (deployed
        # configs, pre-reconcile) never re-introduces the deprecated form.
        allowed_tools = [t for t in self.config.tools.allowed if t != "Skill"]

        # P-5a: installed ⇒ granted, by construction — server-level grants
        # derived from the SAME resolved artifacts the loader consumes.
        for grant in grants_for_resolution(resolution):
            if grant not in allowed_tools:
                allowed_tools.append(grant)

        # S8 plugin access profiles: the plan is read HERE, from the live
        # snapshot, at construction — never carried across an await. The
        # guard matcher is the barrier (deny unless the exact name is in the
        # profile); the list hygiene only decides visibility. Both are no-ops
        # for an unprofiled build.
        _plan_tier = (self._agent_registry.tier_for_role(self.config.role)
                      if self._agent_registry is not None else None)
        _plan = profile_plan(
            resolution, target=f"{_plan_tier or 'resident'}:{self.config.role}")
        allowed_tools, _profile_denies = apply_profile_plan(allowed_tools, [], _plan)
        from hooks import profile_guard_matcher
        _profile_guard = profile_guard_matcher(_plan)
        if _profile_guard is not None:
            hooks["PreToolUse"] = [*hooks.get("PreToolUse", []), _profile_guard]

        # Resolve role-aware MCP servers only after every config/plugin grant
        # is known so SDK factories can expose the exact authorized schemas.
        mcp_servers = self._mcp_registry.resolve(
            self.config.mcp_server_names,
            role=self.config.role,
            allowed_tools=allowed_tools,
        )
        # #1091: connect with the published tool surfaces the turn's resume
        # decision gated on, not whatever a publication since has registered.
        armed = _prompt_surface_var.get()
        if armed is not None:
            for name, config, _surface in armed.tool_servers:
                mcp_servers[name] = config
        skills = (
            "all" if getattr(self.config.tools, "skills", "all") == "all"
            else None
        )
        _denied = [*self.config.tools.disallowed, *_profile_denies]

        options = ClaudeAgentOptions(
            model=self.config.model,
            effort=effort_for(self.config.model),
            cli_path=CLAUDE_CLI_PATH,
            max_buffer_size=SDK_MAX_BUFFER_SIZE,
            system_prompt=system_prompt,
            tools=builtin_tools(allowed_tools, skills=skills == "all",
                                main=main is not None),
            allowed_tools=allowed_tools,
            # Code-mandatory, whatever runtime.yaml says: the CLI's
            # cross-session tools (claude_runtime.CROSS_SESSION_TOOLS). A
            # main alone keeps ``SendMessage`` and the sub-agent tools.
            disallowed_tools=(
                main_session_disallowed(_denied) if main is not None
                else with_cross_session_tools_denied(_denied)),
            settings=(main_session_settings() if main is not None
                      else cli_session_settings()),
            permission_mode=self.config.tools.permission_mode or "acceptEdits",
            max_turns=self.config.tools.max_turns,
            mcp_servers=mcp_servers if mcp_servers else {},
            hooks=hooks,
            cwd=agent_home,
            resume=resume_sid,
            setting_sources=["project"],
            skills=skills,
            # Task 5 verified: no runtime-identity string to fix here — this
            # passes only `rp.path`, never `rp.name`/`rp.manifest_name`. The
            # CLI loads `.claude-plugin/plugin.json` itself from that path
            # and namespaces the plugin's own tools off `plugin.json.name`,
            # which for an owned artifact already IS the manifest name (the
            # scoped `<owner>.<manifest_name>` form only ever lives in the
            # REGISTRY, never written into the artifact's own plugin.json).
            plugins=[{"type": "local", "path": rp.path}
                     for rp in resolution.plugins],
            # #429: the other half of the withhold relaxation. A plugin that
            # declares casa.setupProvides is no longer
            # withheld for those vars, but the CLI expands an UNDEFINED
            # ${VAR} to the LITERAL string — so each still-unresolved
            # declared var is pinned to "" here, and the plugin's MCP server
            # sees a genuinely empty value instead of a placeholder
            # credential. Never overrides a wired value (the helper emits
            # only unresolved vars), so this is {} on a fully-wired system.
            env={**sanitized_env_for_resolution(resolution), **_broker_env},
            # P-5b: an agent has no permission relay — fail closed on
            # ungranted tools instead of hanging on CC's prompt. New closure
            # per build is fine: the pool reuses clients, not options objects.
            can_use_tool=make_fail_closed_can_use_tool(self.config.role),
            # Partial-message streaming: SDK partial StreamEvents are opt-in
            # and constant per channel, so this stays pool-key compatible.
            # Channels outside _PARTIAL_CHANNELS are byte-for-byte unaffected
            # — StreamEvents simply never arrive when this is False.
            include_partial_messages=(channel in _PARTIAL_CHANNELS),
        )
        if main is not None:
            options = self._as_main(options, main)
        return sdk_logging.with_stderr_callback(options, engagement_id=None)

    def _main_identity(
        self, msg: BusMessage, *, use_pool: bool,
    ) -> MainIdentity | None:
        """Who the main is that *msg*'s turn belongs to; ``None`` for every
        turn that is not a main's.

        A main is this agent's pooled Telegram conversation with the operator
        Casa is configured with: a Telegram message that takes the pooled
        path (*use_pool*, as the turn decided it: a scheduled turn does not),
        whose chat is the operator's private chat as configured now, for an
        agent that has a chat (:meth:`_own_main`). His summons in a group
        belongs to it (the turn's chat is his own; the group is only where
        its answer is shown), and so does a turn Casa itself starts in his
        chat. Voice, a webhook, a scheduled turn, a friend's summons, a group
        chat and, with no operator configured, every chat are not a main's."""
        if not use_pool or msg.channel != "telegram":
            return None
        main = self._own_main()
        if main is None or str(msg.context.get("chat_id")) != str(main.chat_id):
            return None
        return main

    def _own_main(self) -> MainIdentity | None:
        """This agent's main with the operator Casa is configured with now;
        ``None`` for an agent that has no chat (a resident on Telegram has
        one, and a specialist that declares its own), with no operator
        configured, and while its bot has no id.

        The identity is the same for every turn of the session: its bot is
        the agent's own (Casa's for an agent with none), whatever bot a turn
        was born on."""
        if not has_chat(self.config):
            return None
        from authz_grants import _live_operator_identity
        from channels.telegram_transport import telegram_transport
        from channels.tg_address import EndpointNotReady
        from ingress_identity import TELEGRAM_OPERATOR_CLEARANCE

        live = _live_operator_identity()
        transport = telegram_transport()
        if live is None or transport is None:
            return None
        chat_id, person = live
        role = self.config.role
        try:
            bot_id = transport.route_for(role)
        except EndpointNotReady:
            return None
        if not isinstance(bot_id, int):
            return None                      # the bot has no id yet
        return MainIdentity(
            role=role, role_id=self.config.role_id, person=person,
            chat_id=chat_id, bot_id=bot_id,
            clearance=TELEGRAM_OPERATOR_CLEARANCE,
            channel_key=build_scoped_session_key("telegram", role, chat_id),
            name=main_name(role, person),
        )

    # -- the agent's side of its main ------------------------------------

    def _main_client(self, identity: MainIdentity,
                     built: dict | None = None) -> dict[str, Any]:
        """What makes a pooled client the client of this agent's main (the
        pool's ``tree_factory``), built anew for each client: the facts of
        its stream, the record a call runs under while no turn of Casa's is
        running (:meth:`_between_turns`), one record per helper, built at
        the helper's first call and kept until the helper ends
        (:meth:`_worker_origin`), what is done about each fact the client's
        reader reports (:meth:`_on_fact`), the mark that a write of Casa's
        was taken up there (the conversation is resumed), and what is done
        when the client is lost with work in flight (:meth:`_main_lost`).

        *built* is what the build of the client's options recorded: under
        ``"client"`` the id its plugins call Casa back with (none for a
        session without plugins). Casa's records of their calls carry no
        expiry in a main, so they are closed here: a helper's when the reader
        reports that helper's end (a helper's id is the id of its task), the
        main's own at the result of each of its turns, and all of them when
        the client is closed."""
        state = TreeState(on_casa_turn=functools.partial(
            _resumed_mains.add, identity.channel_key))
        helpers: dict[str, dict] = {}
        client_id = (built or {}).get("client")

        def worker_origin(agent_id: str) -> dict:
            record = helpers.get(agent_id)
            if record is None:
                record = helpers[agent_id] = self._worker_origin(
                    identity, agent_id)
            return record

        async def on_fact(frame: Any, cost: float | None, casa: bool) -> None:
            task_id = getattr(frame, "task_id", None)
            # The reader reports a helper's frame only when it starts or ends
            # the helper; a helper continued by its id starts again.
            if task_id is not None:
                if task_id in state.workers:
                    logger.info("helper_started role=%s helper=%s",
                                identity.role, task_id)
                else:
                    logger.info("helper_ended role=%s helper=%s status=%s",
                                identity.role, task_id,
                                getattr(frame, "status", None))
            try:
                if task_id is not None and task_id not in state.workers:
                    helpers.pop(task_id, None)      # that helper has ended
                    _close_plugin_calls(client_id, task_id)
                elif isinstance(frame, ResultMessage):
                    _close_plugin_calls(client_id, None)
            except Exception:  # noqa: BLE001 — the fact is still taken in
                logger.warning("main session: plugin call records not closed",
                               exc_info=True)
            await self._on_fact(identity, frame, cost, casa, state.failure)

        return {
            "tree": TreeBinding(identity=identity, state=state,
                                worker_origin=worker_origin),
            "between_turns": functools.partial(self._between_turns, identity),
            "on_fact": on_fact,
            "on_lost": functools.partial(self._main_lost, identity),
            "on_closed": functools.partial(_close_client_calls, client_id),
        }

    def _main_lost(self, identity: MainIdentity) -> None:
        """The client of *identity*'s main was closed or lost with work in
        flight (never by a reset or by Casa stopping): the conversation is no
        longer resumed, and the agent Casa runs for the role now (after a
        reload, the replacement; when the role is gone, nobody) is asked to
        carry on."""
        _resumed_mains.discard(identity.channel_key)
        current = (getattr(active_runtime, "agents", None) or {}).get(identity.role)
        if current is None:
            logger.info("main of %s lost its work; the role is not run any more",
                        identity.role)
            return
        current.ask_to_carry_on()

    def ask_to_carry_on(self) -> None:
        """Dispatch ``role_tree.CARRY_ON_LINE`` to this agent's main as a
        line of Casa's own, marked ``carry_on``: its text is not posted, and
        it runs only on a conversation that is resumed (``_process``). While
        one is on its way to the main, from its dispatch until its turn has
        returned, no second one is dispatched. Nothing for an agent with no
        main now, or with no bus."""
        identity = self._own_main()
        bus = getattr(active_runtime, "bus", None)
        if identity is None or bus is None:
            return
        key = identity.channel_key
        if key in _carry_on_owed:
            return
        _carry_on_owed.add(key)
        line = note_message(identity, role_tree.CARRY_ON_LINE, carry_on=True)
        task = asyncio.get_running_loop().create_task(
            _dispatch_carry_on(bus, line, key))
        _carry_on_tasks.add(task)
        task.add_done_callback(_carry_on_tasks.discard)

    def _carry_on_due(self, channel: str, channel_key: str) -> bool:
        """Under the session gate: whether a line asking the main of
        *channel_key* to carry on is to run. Not when a turn of Casa's has
        resumed the conversation since Casa started or since the main was
        lost (it was told what did not finish), and not when the
        conversation would not be resumed (more than its window quiet, its
        prompt changed, or a reset retiring it): the line never starts one."""
        if channel_key in _resumed_mains:
            logger.info("line asking %s to carry on ended: another turn resumed "
                        "the conversation first", self.config.role)
            return False
        decision = _resume_decision(
            channel, self._session_registry.get(channel_key),
            datetime.now(timezone.utc),
            role_id=self.config.role_id,
            binding_digest=self.config.binding_digest,
            prompt_surface_digest=_armed_surface_digest(),
        )
        retiring = getattr(self._session_registry, "retirement_pending",
                           lambda _k: False)(channel_key)
        if decision.action != "resume" or retiring:
            logger.info("line asking %s to carry on ended: nothing to resume (%s)",
                        self.config.role, "retiring" if retiring else decision.reason)
            return False
        return True

    def _between_turns(self, identity: MainIdentity) -> dict:
        """The record a call in *identity*'s main runs under while no turn of
        Casa's is running there: in a turn the SDK started (a colleague's
        message, a helper's result) and between turns. It is the record of a
        line Casa wrote with nothing in it, built anew each time, with a
        correlation id and a scope of its own: nobody's message, so nothing
        that needs a message of the person's runs under it, and a card raised
        under it is posted at the call."""
        note = note_message(identity, "")
        scope = TurnScope.mint(note, self.config)
        record = self._origin_for(note, scope, cid=note.context["cid"])
        # Nothing of such a turn's text is captured; a message the agent
        # sends on purpose under this record is.
        scope.capture_sent = self._keeps_sent(note, record,
                                              identity.channel_key)
        return record

    def _keeps_sent(self, msg: BusMessage, origin: Mapping[str, Any],
                    channel_key: str, *, scheduled: bool = False):
        """What keeps the messages ``send_message`` sends under a record
        that captures nothing else: a line of Casa's in a main, a turn the
        SDK started there, and between turns. The agent's own text there is
        not shown and not captured; what it posts on purpose is a message of
        its conversation with the person, labelled and floored as a turn's
        own message is, from the record's route and clearance, and filed under
        the session the main of *channel_key* last announced (the ``init``
        of its latest turn, ``_on_fact``). It registers no run: no
        transcript is held for it. ``None`` off a write-trusted channel."""
        keeper = _TurnCapture.for_turn(
            role=self.config.role, msg=msg, user_text="", origin=origin,
            scheduled=scheduled, delegated_result=False,
            speaker_kind=("specialist" if self._runs_specialist_session
                          else "resident"))
        if keeper is None:
            return None
        keeper.chat_session = lambda: self._main_session.get(channel_key)
        return keeper.sent

    def _worker_origin(self, identity: MainIdentity, agent_id: str) -> dict:
        """The record the calls of the helper *agent_id* of *identity*'s main
        run under, whatever turn is running meanwhile: as
        :meth:`_between_turns`, under a correlation id that names the
        helper."""
        note = note_message(identity, "")
        note.context["cid"] = "w-" + agent_id
        return self._origin_for(note, TurnScope.mint(note, self.config),
                                cid=note.context["cid"])

    async def _on_fact(self, identity: MainIdentity, frame: Any,
                       cost: float | None, casa: bool,
                       failure: role_tree.PrivateFailure | None = None) -> None:
        """One fact the reader of *identity*'s main reports, awaited between
        two frames of its stream: an ``init``, a helper's start or end, a
        result. *cost* is a result's own cost; *casa* says the frame is in a
        turn Casa started.

        At the result of a turn the SDK started, that turn's cost is logged
        the way a turn's is, and the session is marked as just used. A turn
        of Casa's does both on its own path. *failure* is how a turn with a
        colleague's message or a helper's completion in it failed: it is
        logged here and told in a task of its own, so the reader never waits
        for Telegram. Nothing here captures anything for memory.

        The reader waits for this, so it waits for nothing a turn holds: the
        one await is the session registry's own short write."""
        key = identity.channel_key
        if (isinstance(frame, SystemMessage)
                and getattr(frame, "subtype", None) == "init"):
            self._sdk_turn_started[key] = time.monotonic() * 1000
            from memory import transcript_runs
            sid = transcript_runs.session_of(frame)
            if sid:
                self._main_session[key] = sid
            return
        if not isinstance(frame, ResultMessage):
            return
        started_ms = self._sdk_turn_started.pop(key, None)
        if casa:
            return
        sdk_logging.log_turn_done(
            frame, cost_usd=cost,
            started_ms=(started_ms if started_ms is not None
                        else time.monotonic() * 1000))
        if failure is not None:
            agents = getattr(active_runtime, "agents", None) or {}
            senders = {role: agents[role].config for role in failure.senders if role in agents}
            logger.warning("sdk_turn_failed role=%s error=%s senders=%s",
                           identity.role, failure.kind, ",".join(senders) or "-")
            task = asyncio.create_task(self._tell_private_failure(senders))
            _notice_tasks.add(task)
            task.add_done_callback(_notice_tasks.discard)
        await self._session_registry.touch(key)

    async def _tell_private_failure(self, senders: dict[str, AgentConfig]) -> None:
        """Try once to tell the person that a turn the SDK started failed,
        naming the colleagues in *senders*. Casa says it, not an agent: a
        turn of an agent's could fail the same way, or start a loop."""
        if process_stopping():
            return
        try:
            import tools
            names = [role_tree.display_name(cfg) for cfg in senders.values()]
            work = "work in the background"
            if names:
                what = "a message" if len(names) == 1 else "messages"
                work = f"{what} from {' and '.join(names)}"
            line = (f"{role_tree.display_name(self.config)} hit an error on {work} "
                    "and did not finish. If you still need it, ask again.")
            await tools.tell_casa_notice(line, *senders, include_resident=True)
        except Exception as exc:  # noqa: BLE001 — no retry
            logger.warning("SDK turn notice failed for %s: %s", self.config.role,
                           type(exc).__name__)

    async def _note_to_main(self, identity: MainIdentity, line: str) -> None:
        """Dispatch *line* to *identity*'s main as a line of Casa's own: a
        turn of the main's, after any it is running now. A runtime with no
        bus, or one that does not take it, drops it with a warning."""
        bus = getattr(active_runtime, "bus", None)
        try:
            taken = (await bus.send_checked(note_message(identity, line))
                     if bus is not None else "no bus")
        except Exception:  # noqa: BLE001 — a lost line never fails the turn
            logger.warning("main session: a line for %s was not dispatched",
                           identity.role, exc_info=True)
            return
        if taken != "accepted":
            logger.warning("main session: a line for %s was not dispatched: %s",
                           identity.role, taken)

    def close_main(self) -> Coroutine[Any, Any, None] | None:
        """The close of the client this agent's main has now, and of nothing
        else of the agent's, for the caller to run: the main's next turn
        starts the session on its current options. ``None`` when the main has
        no client now.

        Which client is decided here, at the call. The close then takes the
        main's session write gate, and closes that client only if the pool
        still holds it under the main's key: a client a turn has built there
        meanwhile is left as it is.

        Closing takes the client out of the pool before it waits for a turn
        that is running, and a Stop finds a turn through the pool: closed
        under the gate, no turn of Casa's is running in the main, so a reply
        that was under way can still be stopped to its end. A main closed
        with work in flight has lost it, as any client does (its
        ``on_lost``)."""
        identity = self._own_main()
        if identity is None:
            return None
        key = identity.channel_key
        client = self._pool._entries.get(key)
        if client is None:
            return None

        async def close() -> None:
            async with session_write_gate(key):
                await self._pool.close_key(key, only=client)
        return close()

    def _main_connected(self, identity: MainIdentity) -> bool:
        """Whether the session of *identity*'s main has a live process now
        that a colleague's message can go to as it is: its pooled client is a
        main's, is idle or in a turn, and was built since the plugin
        environment last changed or has work in flight. The pool reuses a
        client for a turn of Casa's by the same rule."""
        entry = self._pool._entries.get(identity.channel_key)
        return (entry is not None and entry.is_main
                and entry.state in ("warm", "in_turn")
                and (entry.env_generation == plugin_env_conf.applied_generation()
                     or entry.work_in_flight))

    def previous_settings_in_use(self) -> bool:
        """Whether a connected session of this agent's was started before the
        plugin environment last changed, and so still runs on the earlier
        values. For ``verify_plugin_state``; read-only."""
        return bool(self._pool.behind(plugin_env_conf.applied_generation()))

    async def wake_main(self, sender: str) -> str | None:
        """Make sure this agent's main is there to take a message from the
        colleague named *sender*: ``None`` when it is, else the line the
        sender is told. Called by the hook of the sender's main, for the
        recipient's agent, before the message is sent.

        Whatever the state of its process, a role whose chat the person has
        not opened cannot be reached: nothing it showed him would arrive. Nor
        can one whose bot is not up: a specialist posts through its own
        endpoint, the resident through Casa's. A main that is connected is
        taken as it is: nothing is written to it and nothing is waited for,
        whatever turn it is in. An idle one is started with a turn of its
        own, a line of Casa's dispatched like any message, and the sender
        waits until that turn has ended, for at most
        ``role_tree.WAKE_WAIT_S``, past which the colleague is not reached
        now: a turn that fails closes the client, and a message already
        waiting behind it would be lost with it (the CLI retries for minutes
        before it reports an outage). A main another sender is waking is
        waited for the same way, without a second line. A connected main with
        nothing in flight whose client was built before the plugin
        environment last changed is started the same way: the line's turn
        replaces its client (:meth:`_main_connected`).

        The colleague's message itself is delivered by the SDK, not by a
        turn of Casa's, so this is the one place its recipient's plugin
        settings can be brought up to date before it arrives."""
        role = self.config.role
        name = (self.config.character.name or "").strip() or role
        unreachable = f"{name} can't be reached right now."
        blocked = self._chat_unreachable()
        if blocked == "not_open":
            return (f"{name} can't be reached: that chat hasn't been "
                    "opened yet. Tell the person to open it, then ask "
                    "again.")
        if blocked is not None:
            return unreachable
        identity = self._own_main()
        if identity is None:
            return unreachable
        key = identity.channel_key
        if key not in _wake_turns:
            if self._main_connected(identity):
                return None
            bus = getattr(active_runtime, "bus", None)
            if bus is None:
                return unreachable
            note = note_message(
                identity, f"{sender} is about to write to you. Nothing to do yet.")
            _wake_turns[key] = (note.id, asyncio.Event())
            if await bus.send_checked(note) != "accepted":
                _wake_turn_ended(note.id)
                return unreachable
        waking = _wake_turns.get(key)
        if waking is not None:
            try:
                async with asyncio.timeout(role_tree.WAKE_WAIT_S):
                    await waking[1].wait()
            except TimeoutError:
                entry = self._pool._entries.get(key)
                if entry is None or entry.state not in ("new", "in_turn"):
                    # Neither connecting nor in a turn: the line's turn may
                    # never run, and the next sender starts over.
                    _wake_turn_ended(waking[0])
                return unreachable
        return None if self._main_connected(identity) else unreachable

    def _chat_unreachable(self) -> str | None:
        """Why this agent's chat with the operator cannot be posted to now:
        ``"not_open"`` for an agent with a chat of its own that the person
        has never opened; ``"unreachable"`` for a chat he opened before that
        is not open now, whatever keeps it so, and while the bot the agent
        posts through (its own, or Casa's for the resident) is not up;
        ``None`` when it can."""
        import own_voice
        from channels.telegram_transport import telegram_transport

        if self.config.own_chat is not None:
            # The lifecycle's own state, not the rule its surfaces post by:
            # that rule also lets them post while the agent's first greeting
            # is on its way, in a chat that is not open yet.
            if own_voice.own_chat_state(self.config.role) != "open":
                return ("unreachable"
                        if own_voice.chat_was_opened(self.config.role)
                        else "not_open")
            endpoint = own_voice.endpoint_for(self.config.role)
        else:
            transport = telegram_transport()
            try:
                endpoint = (transport.casa_endpoint()
                            if transport is not None else None)
            except RuntimeError:        # a transport with no Casa endpoint
                endpoint = None
        if endpoint is None or not endpoint.is_ready:
            return "unreachable"
        return None

    def _as_main(
        self, options: ClaudeAgentOptions, main: MainIdentity, *,
        pad_callers: Any = None,
    ) -> ClaudeAgentOptions:
        """*options* with what only a main's session carries: its name, by
        which another main addresses it, and the echo of each message Casa
        writes into it; its one helper definition, a sub-agent of this role
        that runs in the background with the session's own tools and skills
        less the tools of Casa's it would be refused
        (``role_tree.worker_casa_tools``), on the model ``session.helper_model``
        names or else the main's, at the effort Casa passes for that model,
        on the role's own prompt as a run for another agent's task
        gets it and the helper's rules (``role_tree.worker_prompt``), with the
        tools of Casa's it can call, its memory reads and its own pad
        (``role_tree.worker_callable_tools``): no
        memory view, nothing of the chat, nothing only the main is told; and
        the hook that checks whom the session writes to and what
        a helper calls; and the hook that, after a compaction, tells the
        session which of its helpers are still running; and the long-session
        compaction window every main is started with.

        *pad_callers* is the table the pad of *options* was attached with
        (``scratchpad.PadCallers``): the hook records in it who makes each
        call to the pad and the pad's handler reads it, so the main and each
        helper work on a pad of their own. A pad attached without one works
        on one key whoever calls, so options that carry such a pad are
        refused.

        Last of all, every hook of the session is wrapped so that a helper's
        call runs under the helper's own record (``role_tree.wrap_hooks``):
        nothing the builders add comes after this."""
        import scratchpad
        import tools as tools_mod
        from claude_runtime import long_session_env
        from hooks import main_compaction_matcher, tree_matcher

        servers = options.mcp_servers if isinstance(options.mcp_servers, dict) else {}
        if scratchpad.SERVER in servers and pad_callers is None:
            # A helper may call the pad: one that cannot tell its callers
            # apart would hand every helper the main's notes.
            raise RuntimeError("a main's pad must know who calls it")
        hooks = dict(options.hooks or {})
        hooks["PreToolUse"] = [
            *hooks.get("PreToolUse", []),
            tree_matcher(_live_role_map,
                         functools.partial(_wake_colleague, main.role),
                         pad_callers=pad_callers),
        ]
        hooks["SessionStart"] = [*hooks.get("SessionStart", []),
                                 main_compaction_matcher()]
        hooks = role_tree.wrap_hooks(hooks)
        display = role_tree.display_name(self.config)
        helper_model = self.config.session.helper_model or self.config.model
        # Casa's tools this session is offered, by full name: the framework
        # server's (built with this selector) and the pad when it is attached.
        # A helper is not offered those it would be refused.
        offered = [f"mcp__casa-framework__{t.name}" for t in
                   tools_mod.select_casa_tools(frozenset(options.allowed_tools))]
        if scratchpad.SERVER in servers:
            offered.append(scratchpad.GRANT)
        _kept, hidden = role_tree.worker_casa_tools(offered)
        # The helper is told the tools of Casa's it can call: those it is
        # offered and kept, less what the session denies; the memory reads
        # when the framework server is attached, the pad when the pad is.
        casa_tools = tuple(
            name for name in role_tree.worker_callable_tools(
                offered, options.disallowed_tools or ())
            if name == scratchpad.GRANT
            or (name.startswith("mcp__casa-framework__") and "casa-framework" in servers))
        return dataclasses.replace(
            options,
            hooks=hooks,
            env={**(options.env or {}), **long_session_env()},
            extra_args={**(options.extra_args or {}),
                        **main_extra_args(main.name)},
            agents={f"{self.config.role}-worker": AgentDefinition(
                description=(f"{display}'s helper: one piece of {display}'s "
                             "work, done in the background."),
                prompt=role_tree.worker_prompt(
                    self.config, tools_mod.role_prompt(self.config), casa_tools),
                background=True,
                model=helper_model,
                effort=effort_for(helper_model),
                disallowedTools=hidden or None,
            )},
        )

    async def _build_specialist_session_options(
        self, *, channel: str, channel_key: str, resume_sid: str | None,
        memory_view: Any, main: MainIdentity | None = None,
    ) -> ClaudeAgentOptions:
        """The connect-time options of a specialist's own conversation.

        The surface is the specialist's, exactly as its tasks get it: the
        options come from ``tools._build_specialist_options`` (its inbox, its
        guest, stop-work and ``send_message`` grants, its
        plugins under its own profile and protected-call authorization), built from THIS agent's resolved
        plugin snapshot so the binding a verify reads is the one the session
        loads. Nothing of the resident's builder applies: no compiled-bundle
        projection, no ``<delegates>`` block, no resident write
        guards. On top come what a conversation carries and a task does not:
        the memory view this session was given, the channel context, the
        read-evidence hooks, the resume of its session and the tool surfaces
        its resume decision gated on — and then the session's extras (the
        long-run compaction window, its pad), as a task applies them. A new
        session starts a new pad: the pad lives as long as its session.

        *main*: as for :meth:`_build_options`. The specialist's builder gives
        a main its tools, its denials, its settings and its plugins' mark;
        what a main is told, its name, helper definition and hook are added
        here."""
        import specialist_session
        import tools as tools_mod

        resolution = await self._get_plugin_resolution()
        options = await asyncio.to_thread(functools.partial(
            tools_mod._build_specialist_options, self.config,
            resolution=resolution, main=main is not None))

        memory_block = memory_view.text if memory_view is not None else ""
        base = options.system_prompt if isinstance(options.system_prompt, str) \
            else self.config.system_prompt
        if memory_block:
            base = f"{memory_block}\n\n{base}"
        system_parts = [base, _channel_context_block(channel)]
        # A main is told, last, how to work with its helpers and colleagues:
        # this turn's surface, the one its resume was decided on and its
        # registration stores; whenever that surface is a main's, as in
        # ``_build_options``. A specialist holds no tool to delegate with, so
        # no ``<delegates>`` block.
        surface = _carried_prompt_surface(
            self.config.role, self.config.delegates, self._agent_registry,
            live_names=_live_agent_directory(),
            allowed_tools=self.config.tools.allowed,
            main=main, name=role_tree.display_name(self.config))
        if surface.main:
            system_parts.append("\n" + surface.main)
        system_prompt = "\n".join(system_parts)
        self._stash_explanation_draft(
            projection="legacy", bundle=None, system_prompt=system_prompt,
            memory_view=memory_view,
        )

        hooks = dict(options.hooks or {})
        for _event, _matchers in read_evidence_matchers(self.config.role).items():
            hooks[_event] = [*hooks.get(_event, []), *_matchers]
        mcp_servers = dict(options.mcp_servers or {})
        armed = _prompt_surface_var.get()
        if armed is not None:
            for name, config, _surface in armed.tool_servers:
                mcp_servers[name] = config
        options = dataclasses.replace(
            options, system_prompt=system_prompt, hooks=hooks,
            mcp_servers=mcp_servers, resume=resume_sid,
            include_partial_messages=(channel in _PARTIAL_CHANNELS),
        )

        extras = _session_extras_var.get()
        pad_callers = None
        if extras is not None:
            if resume_sid is None:
                specialist_session.release_pad(channel_key)
            if main is not None and extras.pad is not None:
                # One table for this build, so for this one client: its tree
                # hook records who makes each call to the pad and the pad's
                # handler reads it. A client built again gets its own.
                import scratchpad
                pad_callers = scratchpad.PadCallers()
            options = extras.apply(options, callers=pad_callers)
        if main is not None:
            options = self._as_main(options, main, pad_callers=pad_callers)
        return sdk_logging.with_stderr_callback(options, engagement_id=None)

    def _make_on_message(
        self,
        on_token: OnTokenCallback | None,
        turn_guard: VoiceTurnGuard | None = None,
        settle_evidence: bool = True,
        scope: TurnScope | None = None,
        capture: Callable[[str, Any], Awaitable[None]] | None = None,
        observe: Callable[[Any], Awaitable[None]] | None = None,
    ):
        """Build the per-turn ``on_message(sdk_msg)`` handler + its ``state``.

        ``capture``, when given, is awaited with each text-bearing message's
        folded text (and the message) before that text is emitted: the
        turn's memory capture of what the resident wrote. ``observe``, when
        given, is awaited first with every message: it names the session the
        turn's run captures from before anything of it is captured.

        Reproduces today's per-message body VERBATIM (Phase 4b sdk_logging
        dispatch wrapped in try/except, tool_names_by_id, idx counter,
        started_ms, E-2 streaming concat into state["text"] with cumulative
        on_token, usage extraction into state["usage"]) — MINUS session-id
        capture, which the warm client / pool now owns (spec Q7). A fresh state
        per call resets the streaming accumulator per attempt (spec §3.2).
        ``state["session_id"]`` is not that capture: the pool hands a session
        id out only for a turn that succeeded, and this is the session a
        FAILED attempt's messages named, read by the turn's failure handling.

        Partial-message streaming (voice and Telegram turns; AR-A/AR-B/AR-E):
        ``state["partial"]`` accumulates the in-flight message's text deltas
        from ``StreamEvent`` messages, which are only ever produced when
        ``include_partial_messages=True``, i.e. voice and Telegram turns (see
        ``_build_options``); a sub-agent's deltas are skipped, and its finished
        messages are not folded (#1587). ``_cum()`` is
        the single pinned formula (AR-A) joining the folded ``state["text"]``
        to the in-flight partial with the same "\\n\\n" separator the
        canonical fold uses, so a partial emission and the eventual fold
        never disagree — this is what makes message N+1's FIRST partial
        emission already carry the joiner.
        ``state["last_emitted"]`` dedupes: on_token only fires when the
        computed cumulative actually changed (AR-A/AR-B)."""
        from memory.transcript_runs import session_of
        state: dict[str, Any] = {
            # Whether any message of this attempt arrived, and the SDK
            # session its messages name. A fault's handling reads both: an
            # attempt that received nothing never started its turn, and one
            # that ran a tool has a session worth keeping.
            "received": False,
            "session_id": None,
            "text": "",
            # #1075: the same fold, one entry per text-bearing message — the
            # only place message boundaries exist. ``text`` is their join.
            "messages": [],
            "usage": {},
            "idx": 0,
            "started_ms": time.monotonic() * 1000,
            "tool_names_by_id": {},
            "partial": "",
            "last_emitted": "",
            # #521 setup-outcome evidence: the session's init tool list
            # (None until an init SystemMessage arrives — a warm-reuse turn
            # replays none, which reads as availability UNKNOWN) and each
            # observed tool result's is_error, keyed like tool_names_by_id.
            "available_tools": None,
            "tool_results": {},
            # #1010: the target of each delegate_to_agent call (its `agent`
            # input, the schema's one required field), keyed like
            # tool_names_by_id — a specialist-courier setup row is consumed
            # only by a non-error delegation to ITS target, never by one to
            # some other agent (diff round 3, Astra S1). Round 4 caught this
            # reading a field the schema does not have, and the fixture
            # supplying the same wrong field: pinned against the schema now.
            "delegate_targets_by_id": {},
            # #1003: wall-clock instant each tool_use block was observed — a
            # lower bound on that tool's execution start, the per-invocation
            # fence evidence settlement compares with the release stamp.
            "tool_use_at": {},
            # #1252: where this attempt's operator-visible words stop because
            # a protected call is waiting on the operator's approval.
            "approval_cut": ApprovalCut(),
        }

        def _cum() -> str:
            return (
                state["text"]
                + ("\n\n" if state["text"] and state["partial"] else "")
                + state["partial"]
            )

        async def _emit(cum: str, *, partial: bool) -> None:
            """Hand *cum* to ``on_token``, unless it is silence (#666).

            The one emission path for both sites, in one order: compute the
            cumulative, decide the HOLD on the UNFILTERED cumulative, emit,
            then dedup on the string ACTUALLY handed over.

            The hold carries NO state. It is a pure function of the current
            cumulative, which is the strongest form of "a held cumulative must
            never be recorded as ``last_emitted``": that field is assigned only
            on the line after a real call, so it keeps meaning exactly "the
            last string handed to the callback" and a held value can never
            dedup its own release away. Nothing to reset means AR-E's fresh
            state per attempt holds by construction.

            ``partial`` selects the predicate: prefix-aware for in-flight
            deltas, strict for the canonical fold — see
            ``_may_still_be_silence``.
            """
            if on_token is None:
                return
            # #1252: nothing written after a call that is waiting on the
            # operator's approval is handed over (``last_emitted`` untouched,
            # so a later cumulative is compared with what was really shown).
            if state["approval_cut"].cut is not None:
                return
            if partial:
                # #1512: an unfinished marker at the end of an in-flight
                # cumulative is held until the next delta settles it.
                cum = without_unfinished_sentinel(cum)
            if _may_still_be_silence(cum) if partial else _strips_to_silence(cum):
                return
            # #1038: a stream update is admitted like any other emission —
            # while a disclosure is owed and undischarged, every update
            # written to the draft (or spoken on voice) carries the line at
            # its head, so what is on screen is true at every moment; the
            # reply itself is admitted separately at the end. The hold above
            # ran on the UNANNOTATED cumulative.
            emitted = (scope.admit(IntentKind.STREAM_UPDATE, cum)
                       if scope is not None else cum)
            if emitted == state["last_emitted"]:
                return
            # #1512: admission drops a closing ``<silent/>``; on the partial
            # path the fragments before it were already handed over, and
            # taking them back would make a voice stream restart and say the
            # words again — what is already shown stays as it is.
            if (_SILENCE_SENTINEL in cum
                    and state["last_emitted"].startswith(emitted)):
                return
            await on_token(emitted)
            state["last_emitted"] = emitted

        async def on_message(sdk_msg: Any) -> None:
            state["received"] = True
            state["session_id"] = session_of(sdk_msg) or state["session_id"]
            if observe is not None:
                await observe(sdk_msg)
            # Partial streaming — handled EARLY so a StreamEvent never
            # falls through to the phase4b dispatch below (no per-token log
            # lines, no idx/tool bookkeeping). AR-E: defensive parsing — the
            # CLI can forward raw `error` events with no `delta` key, or any
            # other shape; a malformed event must never abort the turn.
            if isinstance(sdk_msg, StreamEvent):
                # A sub-agent's in-flight text stays out of the stream: two
                # sub-agents writing at once would interleave. Its finished
                # message is not folded either (#1587, below).
                if getattr(sdk_msg, "parent_tool_use_id", None):
                    return
                try:
                    ev = getattr(sdk_msg, "event", None) or {}
                    if ev.get("type") == "content_block_delta":
                        d = ev.get("delta") or {}
                        if d.get("type") == "text_delta":
                            t = d.get("text") or ""
                            if t:
                                state["partial"] += t
                                await _emit(_cum(), partial=True)
                except Exception as stream_exc:  # noqa: BLE001
                    logger.warning(
                        "stream_event dispatch failed: %s", stream_exc,
                        exc_info=True,
                    )
                return

            if turn_guard is not None:
                try:
                    turn_guard.observe(sdk_msg)
                except VoiceToolLoopError as exc:
                    logger.info(
                        "voice_tool_loop_stop reason=%s "
                        "live_context_successes=%d validation_failures=%d",
                        str(exc),
                        turn_guard.live_context_successes,
                        turn_guard.validation_failures,
                    )
                    raise

            # Phase 4b dispatch — wrapped so a malformed block cannot abort the
            # turn (logged + continued).
            try:
                if isinstance(sdk_msg, SystemMessage):
                    sdk_logging.log_system_init(sdk_msg)
                    # #521: the init event's `tools` is the session's actual
                    # tool surface — the availability half of the setup-
                    # episode outcome evidence. Only a positively parsed
                    # list counts; anything else leaves UNKNOWN (None).
                    if getattr(sdk_msg, "subtype", None) == "init":
                        tools = (getattr(sdk_msg, "data", {}) or {}).get(
                            "tools")
                        if isinstance(tools, list):
                            state["available_tools"] = [
                                str(t) for t in tools]
                elif isinstance(sdk_msg, AssistantMessage):
                    state["idx"] += 1
                    sdk_logging.log_assistant_message(sdk_msg, idx=state["idx"])
                    for block in getattr(sdk_msg, "content", []) or []:
                        if isinstance(block, ToolUseBlock):
                            state["tool_names_by_id"][
                                getattr(block, "id", "")
                            ] = getattr(block, "name", "?")
                            if str(getattr(block, "name", "")).endswith(
                                    "__delegate_to_agent"):
                                _inp = getattr(block, "input", None) or {}
                                state["delegate_targets_by_id"][
                                    getattr(block, "id", "")
                                ] = str(_inp.get("agent") or "") \
                                    if isinstance(_inp, dict) else ""
                            state["tool_use_at"][
                                getattr(block, "id", "")
                            ] = time.time()
                            sdk_logging.log_tool_use(
                                block,
                                idx=state["idx"],
                                started_ms=state["started_ms"],
                            )
                elif isinstance(sdk_msg, UserMessage):
                    for block in getattr(sdk_msg, "content", []) or []:
                        if isinstance(block, ToolResultBlock):
                            name = state["tool_names_by_id"].get(
                                getattr(block, "tool_use_id", ""), "",
                            )
                            sdk_logging.log_tool_result(
                                block, idx=state["idx"],
                                started_ms=state["started_ms"], name=name,
                            )
                            # #521: record the result's error flag so the
                            # setup-outcome report can tell "ran" from
                            # "attempted but every result errored".
                            state["tool_results"][
                                getattr(block, "tool_use_id", "")
                            ] = getattr(block, "is_error", None)
                            # #1252: the authorization hook's record for this
                            # call is read HERE, at its result — the CLI writes
                            # the result only after the hook returned, and the
                            # text before it is already folded.
                            if scope is not None:
                                # #1207: a synchronous delegate's call is not
                                # the protected one; its child's outcome was
                                # copied onto this scope by delegation id
                                # before the handler returned. Consumes first,
                                # each record fed to the same cut. #1274: at
                                # any delegate result the fold cannot read (a
                                # result the CLI rewrote, an interrupted
                                # call's text), every record still on the
                                # scope is fed instead — by the routes
                                # measured, those still unpopped belong to this
                                # call or to a sibling of the same response,
                                # whose result folds at this same index. No
                                # earlier attempt can have left one: a turn is
                                # not run again once a tool ran (#1654).
                                _did = (_delegation_id_of(block)
                                        if name == _DELEGATE_TOOL else None)
                                if _did:
                                    _recs = scope.delegated_approvals.pop(_did, ())
                                elif name == _DELEGATE_TOOL:
                                    _recs = tuple(
                                        _r for _k in list(scope.delegated_approvals)
                                        for _r in scope.delegated_approvals.pop(_k))
                                else:
                                    _recs = ()
                                for _i, _rec in enumerate(_recs):
                                    _sub = f"{getattr(block, 'tool_use_id', '')}#{_i}"
                                    state["approval_cut"].observe(
                                        _sub, {_sub: _rec}, len(state["messages"]))
                                state["approval_cut"].observe(
                                    getattr(block, "tool_use_id", ""),
                                    scope.approvals, len(state["messages"]))
                            # #1003: a NON-error result from a plugin tool in
                            # an ordinary turn is evidence a released setup
                            # obligation may rest on. Handed over HERE — under
                            # the session gate and the client lock, before the
                            # reply and before any queued setup turn can hold
                            # the gate — not in the turn's finally. Cheap
                            # prefix check first: setup tools are always
                            # plugin-namespaced.
                            if (settle_evidence
                                    and getattr(block, "is_error", None)
                                    is not True
                                    and name.startswith("mcp__plugin_")):
                                if self._settle_from_tool_evidence(
                                        name, state["tool_use_at"].get(
                                            getattr(block, "tool_use_id", ""))):
                                    # #1052: the settlement cleared a failed
                                    # obligation; refresh the persisted
                                    # health report before this turn's reply
                                    # reads it for its notice.
                                    from tools import (
                                        _refresh_health_after_setup_cleared)
                                    await _refresh_health_after_setup_cleared()
                elif isinstance(sdk_msg, ResultMessage):
                    sdk_logging.log_turn_done(
                        sdk_msg, started_ms=state["started_ms"],
                    )
            except Exception as dispatch_exc:  # noqa: BLE001
                logger.warning(
                    "phase4b dispatch failed: %s", dispatch_exc, exc_info=True,
                )
            # Usage + E-2 streaming concat (session-id capture is the client's).
            if isinstance(sdk_msg, ResultMessage):
                state["usage"] = extract_usage(sdk_msg)
                # #1121: the CLI's turn-limit stop, named by its subtype alone
                # (never empty text, ``is_error`` or ``stop_reason``). The pool
                # returns this result like any non-retryable one and publishes
                # the session; this fact rides the turn report out of
                # ``_process`` without raising (INV-TURN-014).
                if getattr(sdk_msg, "subtype", None) == "error_max_turns":
                    state["limit_stop"] = {
                        "turns": getattr(sdk_msg, "num_turns", None)}
                elif getattr(sdk_msg, "is_error", False) is True:
                    # #1158: any other error result the pool returned rather
                    # than raised. Read only by a silence-forbidden fire, whose
                    # fallback says there was nothing to add — false of this.
                    state["error_result"] = str(
                        getattr(sdk_msg, "subtype", None) or "error")
            elif isinstance(sdk_msg, AssistantMessage):
                if api_error_kind(sdk_msg) is not None:
                    # #568: an API-level fault — a safety refusal included —
                    # arrives as an assistant message whose text block holds
                    # the CLI's OWN error prose (an Anthropic Request ID and
                    # CLI-UI advice among it). That is never the resident
                    # speaking, so it is neither folded into the reply nor
                    # streamed. The turn's verdict is raised by
                    # sdk_client_pool.run_turn_locked; this arm additionally
                    # covers the sub-agent-scoped case that deliberately lets
                    # the turn continue — its prose is still not an answer.
                    # Partial is reset for the same reason the fold below
                    # resets it: nothing stale may bleed into message N+1.
                    state["partial"] = ""
                elif getattr(sdk_msg, "parent_tool_use_id", None):
                    # #1587: a sub-agent's message is written for the agent
                    # that started it, not for the person: it is not folded
                    # into the reply, not captured as the resident's words and
                    # not streamed. Its tool calls were still recorded by the
                    # dispatch above. The main agent's in-flight partial is
                    # left as it is — this message does not supersede it.
                    pass
                else:
                    # E-2: collect TextBlocks of THIS AssistantMessage.
                    msg_text = "".join(
                        b.text for b in getattr(sdk_msg, "content", [])
                        if isinstance(b, TextBlock)
                    )
                    if msg_text:
                        if state["text"]:
                            state["text"] += "\n\n"
                        state["text"] += msg_text
                        state["messages"].append(msg_text)
                        if capture is not None:
                            await capture(msg_text, sdk_msg)
                    # The canonical fold supersedes any in-flight partial for
                    # this message (AR-A/AR-B): reset before computing the
                    # cumulative so a stale partial never bleeds into message
                    # N+1's first delta. Runs unconditionally (even when this
                    # message carried no text, e.g. tool-use-only) so a
                    # tool-only fold never leaves a stale partial dangling —
                    # cum() then equals state["text"] unchanged, which already
                    # matches last_emitted, so no spurious emit follows.
                    state["partial"] = ""
                    await _emit(_cum(), partial=False)

        return on_message, state

    async def invalidate_tool_surface(self) -> None:
        """Reconnect pooled SDK clients against the current MCP schemas."""
        await self._pool.invalidate_all()

    async def aclose(self) -> None:
        """Release pooled SDK clients + reset hook. Safe to call twice; called
        by reload (old instance) and casa_core shutdown."""
        try:
            getattr(self, "_unsub_reset", lambda: None)()
        except Exception:  # noqa: BLE001
            pass
        await self._pool.aclose()

    @property
    def _runs_specialist_session(self) -> bool:
        """Whether this agent's conversation is a specialist's: the one an
        agent with its own chat keeps there. It runs on this class's session
        machinery (key, pool, resume decision, sweep, ``/new``, serial gate)
        with the specialist's own surface — its options from the specialist
        builder, its session extras — never the resident's."""
        return getattr(self.config, "kind", "") == "specialist"

    async def _maybe_prepend_health_notice(
        self, text: str,
    ) -> tuple[str, str | None]:
        """§3.10: prepend a one-line plugin-health notice if the report holds a
        blocking issue for this role.

        #551 (design r3, Sol+Terra): consulted on EVERY eligible turn rather
        than once per Agent instance. The old per-instance one-shot flag could
        not coexist with plugin_health's decaying memo — a turn whose delivery
        silently sent nothing (#556) consumed the flag, and no later turn ever
        asked again, so the memo's "it comes back after the cooldown" guarantee
        was unreachable and a blocking issue stayed unread for the life of the
        instance. plugin_health.pending_notice is now the sole suppression
        mechanism: it decays, so nothing here needs to know whether a send
        succeeded.

        Returns ``(text, notice_or_None)``. The caller hands the notice back to
        ``plugin_health.forget_notice`` if delivery RAISES, which keeps #349's
        immediate retry on a transient send failure — the cooldown covers the
        silent non-delivery it cannot detect (#556), not the loud one it can."""
        if not text:
            return text, None
        import plugin_health
        notice = await asyncio.to_thread(
            plugin_health.pending_notice, self.config.role)
        if notice:
            return f"{notice}\n\n{text}", notice
        return text, None

    @property
    def plugin_binding_snapshot(self) -> "PluginBindingSnapshot | None":
        """§3.9 verify's ONE coherent read (D2). None until first resolve."""
        return self._plugin_snapshot

    @property
    def _plugin_resolution(self):
        """Read-only view for legacy readers; publishing happens ONLY via
        the snapshot (single assignment — the torn pair is impossible)."""
        snap = self._plugin_snapshot
        return snap.resolution if snap is not None else None

    @property
    def active_plugin_binding(self) -> dict[str, str]:
        """Read-only {name: artifact_id} view of the snapshot."""
        snap = self._plugin_snapshot
        return dict(snap.binding) if snap is not None else {}

    async def _get_plugin_resolution(self):
        """Resolve this agent's tier:role plugin assignment to immutable
        artifacts, off-loop + cached per instance (§3.3/§3.9).

        resolve_for reads the process snapshot (refreshed from disk by
        casa_reload BEFORE agent reconstruction), so a fresh Agent always
        rebuilds this — no stale plugin set. Cached even when empty: under the
        registry the result is deterministic, and reconstruction is the
        invalidation seam. D2 (v0.74.0): resolution + binding + generation
        publish together as ONE frozen PluginBindingSnapshot — a concurrent
        §3.9 verify can never observe a torn (resolved, stale-binding) state.
        """
        if self._plugin_snapshot is not None:
            return self._plugin_snapshot.resolution
        async with self._plugin_resolution_lock:
            if self._plugin_snapshot is not None:
                return self._plugin_snapshot.resolution
            tier = None
            if self._agent_registry is not None:      # agent.py:199 attr name
                tier = self._agent_registry.tier_for_role(self.config.role)
            if tier is None:
                # v0.74.1 (live finding 2026-07-13): the AgentRegistry knows
                # only residents + ENABLED specialists, so a reload-
                # constructed DISABLED specialist lands here and the
                # 'resident' fallback resolves the WRONG target — an empty,
                # issueless resolution that looks like a healthy dormant
                # agent. The fallback stays (back-compat; a disabled
                # specialist takes no new turns), but it must be LOUD.
                logger.warning(
                    "plugin resolve tier-miss for role=%s: not in the "
                    "AgentRegistry (disabled specialist?) — falling back to "
                    "resident:%s, which likely resolves NO plugins",
                    self.config.role, self.config.role)
            target = f"{tier or 'resident'}:{self.config.role}"
            resolution = await asyncio.to_thread(
                plugin_registry.resolve_for, target,
            )
            # #424: withhold any plugin whose .mcp.json references env vars
            # not resolved in the effective environment — the CLI passes an
            # undefined ${VAR} through as the LITERAL string, so the plugin's
            # MCP server would start "successfully" with placeholder
            # credentials (observed live: an OAuth URL built with
            # client_id=${GMAIL_CLIENT_ID}). Withheld here, BEFORE the
            # snapshot publishes, so grants, protected_map and the recorded
            # binding all reflect what the session actually loads — verify's
            # FR3 binding comparison then correctly reports reload_required
            # once the secrets are wired. Filed as an env_unresolved issue so
            # the degraded-resolution warning below names it.
            from plugin_grants import withhold_env_unresolved
            resolution, withheld = await asyncio.to_thread(
                withhold_env_unresolved, resolution,
                context=f"{target} session")
            for rp, _missing in withheld:
                resolution.issues.append(plugin_registry.PluginIssue(
                    name=rp.name, target=target, stage="env",
                    reason_code="env_unresolved",
                    artifact_id=rp.artifact_id))
            # D2: ONE assignment publishes resolution + binding + generation
            # together — no torn-read window, ever.
            self._plugin_snapshot = PluginBindingSnapshot(
                resolution=resolution,
                binding=MappingProxyType({
                    rp.name: rp.artifact_id for rp in resolution.plugins}),
                generation=resolution.generation,
            )
            if resolution.issues:
                logger.warning(
                    "plugin resolution degraded for %s: %s", target,
                    [(i.name, i.reason_code) for i in resolution.issues])
            return resolution

    def _log_retry(self, attempt: int, exc: Exception, delay_ms: int) -> None:
        """Emit a single WARNING per retry event (spec 5.2 §3.2)."""
        kind = _classify_error(exc)
        logger.warning(
            "SDK retry: role=%s attempt=%d kind=%s delay_ms=%d exc=%r",
            self.config.role, attempt + 1, kind.value, delay_ms, exc,
        )

    async def _note_resume_health(
        self,
        msg: BusMessage,
        channel_key: str,
        resumed_sid: str | int | None,
        report: dict[str, Any],
        *,
        terminal_kind: ErrorKind | None,
        final_text: str | None,
        current_sid: str | None = None,
    ) -> None:
        """#650: commit one turn's verdict on its conversation's resume health.

        Called ONLY from ``_process`` while the caller still holds
        ``session_write_gate(channel_key)`` — the gate is the ordering
        primitive that lets a queued same-key ask's resume decision observe
        every prior ask's note. Scoped to trusted-ingress turns; strikes
        additionally require that the turn RESUMED.

        Strike (poison evidence): a terminal raise classified SDK_ERROR, or a
        silent return whose consumed retries include SDK_ERROR — the two
        doomed-ask shapes. A terminal RATE_LIMIT/TIMEOUT, and silence whose
        retries carried no SDK_ERROR, are congestion-shaped: no verdict
        either way. Nor does a turn that was stopped before it wrote anything
        carry one; a stopped turn with text is an answer. Reset (health
        evidence): a real answer, or clean silence with no retries consumed —
        a FRESH healthy turn resets too, which is what retires leftover fields
        after the fault-streak escape — or a turn that stopped at its turn
        limit, whatever retries preceded it (#1121: not counted toward the
        streak). Never raises — a bookkeeping failure must not fail a turn
        that already has an answer.
        """
        report["resumed_sid"] = resumed_sid
        report["channel_key"] = channel_key
        if msg.trusted_user_origin is None:
            return
        retries = report.get("retries") or []
        if terminal_kind is not None:
            if resumed_sid is None or terminal_kind is not ErrorKind.SDK_ERROR:
                return
            healthy = False
        elif report.get("limit_stop"):
            # #1121: a turn that ran to its turn limit is not a fault, whatever
            # retries preceded it — the resumed session did its work. Reset,
            # as a limit stop with text already did (INV-TURN-014).
            healthy = True
        elif report.get("stopped") and _strips_to_silence(final_text):
            # Stopped before it wrote anything: the silence says nothing
            # about the session either way.
            return
        elif _strips_to_silence(final_text):
            if ErrorKind.SDK_ERROR in retries:
                if resumed_sid is None:
                    return  # doomed but fresh: not resume evidence
                healthy = False
            elif not retries:
                healthy = True
            else:
                return  # silent after non-SDK retries only: no verdict
        else:
            healthy = True
        try:
            await self._session_registry.note_resume_health(
                channel_key,
                resumed_sid=(
                    str(resumed_sid) if resumed_sid is not None else None
                ),
                current_sid=current_sid,
                healthy=healthy,
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "resume-health note failed for %s (turn unaffected)",
                channel_key,
            )
