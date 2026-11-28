"""Turn provenance: transport x execution-role classifier (A:§1).

This module is the provenance foundation every later ask_user/authz task
gates on. It has two responsibilities:

1. **Sanitization at every external ingress** — ``sanitize_external_context``
   strips a fixed set of Casa-reserved keys from any context dict a caller
   supplies (Telegram update, ``/invoke`` payload, voice SSE/WS payload).
   Callers merge Casa-owned keys back in AFTER sanitizing, so an external
   caller can never spoof provenance-bearing keys.

2. **Turn classification** — ``turn_provenance`` reads the current turn's
   origin (``agent.origin_var``) and engagement binding
   (``tools.engagement_var``) and returns a :class:`Provenance` describing
   *how* the current turn arrived (transport) and *who* is actually
   executing it (execution role).

This module is intentionally leaf-level: it must import neither ``agent``
nor ``tools`` at module scope (both of those modules — directly or
transitively — import a lot, and either could plausibly end up importing
provenance.py in a later task). ``turn_provenance`` imports them lazily,
inside the function body, to avoid any import cycle.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from channels.tg_address import TgAddress

# Keys Casa itself uses to record turn provenance. A caller-supplied
# context (Telegram update payload, /invoke body, voice SSE/WS payload)
# must never be allowed to set these directly — sanitize_external_context
# strips them before Casa's own values are merged in.
# The Casa-dispatched plugin turns whose marker admits the ``setup`` transport,
# each with the reserved key naming the role the turn is FOR (#1015 setup,
# #1046 erase). One table: every site that gates on the marker reads it here,
# so a new kind cannot be admitted at one site and forgotten at another.
CASA_PLUGIN_TURN_TARGETS: dict[str, str] = {
    "plugin_setup": "plugin_setup_target",
    "plugin_erase": "plugin_erase_target",
}

# #1277: a scheduled ask's continuation answered by the operator's own tap
# (the broker's ``answered`` outcome, its actor accepted by
# ``_user_id_is_operator``). Read only to record who started a job that turn
# launches; it is not the turn's speaker and grants nothing. One name, read by
# every site that stamps, copies or reads it.
ANSWERED_BY_OPERATOR = "_answered_by_operator"

# The routing facts a Telegram-bound turn carries: the one reserved key naming
# the bot the turn delivers through (an int bot id, or ``channels.tg_address.
# CASA`` for Casa's own endpoint). Decided once, where the turn or post is born
# (the receiving endpoint, the post, or the dispatcher of a turn with no
# parent), and copied by every builder that derives an origin, context or
# record from another, so a reply never re-derives its bot from the role.
ROUTING_KEYS: tuple[str, ...] = ("_tg_bot",)

# A task's delivery: the one reserved key holding where every post of the task
# physically goes, decided once when the task is born and never recomputed —
# the executor's own chat, the resident's chat for its own work, or ``None`` (the task
# posts nothing). Stored JSON-safe (``TgAddress.to_json()`` or ``None``), since
# an origin may be persisted. Present only on a task's origin: an origin without
# it is not a task, and its posts go to the turn's own chat. Copied with the
# route by every builder that derives a task's origin from another
# (:func:`carry_task_delivery`).
TASK_DELIVERY_KEY = "_task_delivery"
TASK_KEYS: tuple[str, ...] = (TASK_DELIVERY_KEY,)

# The proof that the operator started the task a turn belongs to, and how
# many times a job's owner has heard an end along that task. ``_operator_task``
# is the literal ``True`` only, set by Casa when it gives a job's end to the
# specialist that started it, from the job's recorded starter; ``_owner_pass``
# is that turn's count (an int, 1 or more). Both travel with the origin: down
# a hand-off, into a plugin binding and the turns rebuilt from it, and into a
# job started from such a turn (:func:`carry_task_proof`).
OPERATOR_TASK_KEY = "_operator_task"
OWNER_PASS_KEY = "_owner_pass"

# The approval a configurator run carries: ``{"rid": str, "generation": int}``,
# naming the approval record (:mod:`approval_records`) the run commits under.
APPROVAL_KEY = "_approval"

# A summoned turn's two markers: the group the operator summoned the
# specialist's bot in (``{"id", "title", "type"}``) and the key of the inline
# message bound to the turn. They belong to that one turn: a run or a turn
# derived from it (a delegation, a hand-off, a job's narration) was not
# summoned and must not carry them.
GUEST_KEYS = ("_guest_chat", "_guest_query")

RESERVED_CONTEXT_KEYS = frozenset({
    "synthetic",
    "button_answer",
    # The stored-call marker a pinned one-call turn's origin carries (the
    # run id, the runtime name, the canonical arguments, the label); stamped
    # only by the stored-call settler, never by an ingress.
    "stored_call",
    "execution_role",
    "message_type",
    "source",
    "_voice_route_id",
    "_voice_route_capabilities",
    "_voice_job_control_id",
    "_origin_device_id",
    "_voice_transport",
    "_voice_handoff_reservation",
    # #233/#224: the per-utterance delivery offer says what the ASKING device
    # can receive, and Casa promises on the strength of it. It is stamped from
    # the authenticated route AFTER sanitization; if an external caller could
    # set it in `context`, a client could manufacture a capability it does not
    # have and be promised a delivery it can never receive.
    "_voice_delivery_offer",
    # Release A: unspoofable, server-set origin markers. An external caller
    # (webhook payload, /invoke body) must never set these — the ingress
    # handler stamps them after sanitization so a webhook-origin turn cannot
    # forge "invoke"/"private" clearance (spec A0/A4).
    "_origin_route",
    "_origin_clearance",
    # #1142: the route's `deliver` enum, stamped by the /webhook/{name}
    # dispatch from the route record. A caller that could set it would choose
    # where an untrusted turn's final reply goes.
    "_webhook_deliver",
    # #485: the scheduled-delivery marker. A resident's own time-based trigger
    # turn carries a session-keying LABEL in `chat_id`, not a chat id, so
    # `send_media` had nowhere to deliver. This marker — stamped ONLY by Casa's
    # two time-based dispatch sites, and only for a telegram-channel trigger —
    # is what admits it, with the operator identity resolved at the point of
    # use. Reserved because a caller who could set it would aim a delivery at
    # the operator's DM from a webhook payload: the authenticated webhook route
    # dispatches `MessageType.SCHEDULED` too, which is exactly why eligibility
    # is a marker and never an inference from the message type.
    "_scheduled_delivery",
    # #573: the trigger-lifecycle epoch of the schedule that fired this turn.
    # `ask_user` refuses to raise a keyboard when it is stale, which is how a
    # trigger deleted or rewritten WHILE its turn was already running stops
    # producing questions. Reserved for the same reason as the marker above: a
    # caller who could set it would hand itself a fresh-looking epoch.
    "_scheduled_epoch",
    # #283: live-operator turn marker — the agent-spawn cap exempts a spawn
    # ONLY when this is present (absence = agent context, fail closed), so a
    # caller who could set it through an external context would exempt
    # itself from the cap. Stamped exclusively by the Telegram channel for
    # an authenticated operator sender; synthesized/scheduled/webhook turns
    # never carry it.
    "_operator_turn",
    # Browser executor §5.5: the operator's own typed words for the turn —
    # run admission reads nothing else, so a caller who could set it would
    # admit runs in his name.
    "_operator_words",
    # #1015: the role a Casa-dispatched plugin-setup turn is FOR — the
    # resident that runs the setup tool, or the specialist a courier turn
    # must delegate it to. Stamped only by the setup dispatch worker, beside
    # the `plugin_setup` marker; the grant identity a setup-marked origin
    # yields is bound to it, so a caller who could set it from outside would
    # aim a delivered link, or a protected-tool challenge, at the wrong role.
    "plugin_setup_target",
    # #1046: the same for a Casa-dispatched plugin-ERASE turn, plus the
    # artifact the operator's Erase tap named. The erase tool runs only when
    # the executing session's binding carries that artifact, so a caller who
    # could set it would aim an irreversible erasure at another version.
    "plugin_erase_target",
    "plugin_erase_artifact",
    # ...and the erase run it belongs to: only that run's waiting episode may
    # take its result, so a caller who could set it would answer another run.
    "plugin_erase_episode",
    # ...and the uninstall question it answers: the eraser runs only while
    # that question is still the open one, so these must not be forgeable.
    "plugin_erase_subject",
    "plugin_erase_question",
    # #1038: the live turn scope ``Agent.handle_message`` mints, and the
    # resolved disclosure a stored payload carries to the turn that sends it
    # (a reminder's ``output_note``, a delegation's launch note). Reserved so
    # no external context can hand a turn a scope or a note it did not earn;
    # both are stamped by Casa's own dispatch sites only.
    "_turn_scope",
    "_inherited_note",
    "_scheduled_job",          # S6: a job trigger's fire, never a chat message
    # #1314: the Telegram channel's note of the message an operator's reply
    # answered, which the resident's turn reads into its Casa notes. Stamped
    # only by the channel; a caller who could set it would put words in the
    # turn that read as Casa's own.
    "_reply_note",
    # the Telegram channel's mark that this turn opens an agent's own chat;
    # stamped only by the channel
    "_chat_opening",
    # The operator's own inbound Telegram message, as an address
    # ``[bot_id, chat_id, message_id]``: stamped only by the channel at
    # ingress, and read wherever Casa answers that message as a reply.
    "_tg_request",
    # A reply target Casa chose for a delivery, the same address shape: the
    # channel sends the answer's first message as a reply to it. A caller
    # who could set either would aim Casa's answer at a message of its choice.
    "_reply_to",
    # stamped only by Casa when it continues the configurator after an
    # approval; a caller who could set it would commit under an approval the
    # operator gave for another run
    APPROVAL_KEY,
    # #1378: the file a Telegram caption was written on — Casa's note of it and
    # the turn's own file. Stamped only by the channel; a caller who could set
    # it would put Casa's words in the turn and arm it over a file of its choice.
    "_received_file",
    # The group a specialist's bot was summoned in, and the inline message its
    # turn answers there. Stamped only by the channel, on the operator's
    # summons; a caller who could set them would have a turn allow a group it
    # was never summoned in, or write its text into another turn's message.
    *GUEST_KEYS,
    # The channel's note of the agent's earlier answer a summons replied to,
    # read into the turn's Casa notes; reserved for the reason `_reply_note` is.
    "_guest_reply_note",
    # #1277: stamped only by the scheduled-ask continuation for the operator's
    # answer; a caller who could set it would have a job it starts say the
    # operator asked.
    ANSWERED_BY_OPERATOR,
    # The turn's route: stamped by Casa where the turn is born. A caller who
    # could set it would choose which bot an untrusted turn speaks through.
    *ROUTING_KEYS,
    # A task's delivery: stamped by the task's launcher. A caller who could
    # set it would choose which chat a task's posts land in.
    *TASK_KEYS,
    # Stamped only by Casa at a job's end; a caller who could set either would
    # have a helper's runs start in the operator's name.
    OPERATOR_TASK_KEY,
    OWNER_PASS_KEY,
})


def carry_route(src: Mapping) -> dict:
    """The routing facts of *src*, to spread into a derived origin, context
    or record: ``{k: src[k] for k in ROUTING_KEYS if k in src}``. Absent keys
    stay absent, so a route-less source yields a route-less derivation that
    fails at delivery instead of being given a guessed bot."""
    return {k: src[k] for k in ROUTING_KEYS if k in src}


def drop_guest_markers(ctx: dict) -> dict:
    """Remove the summoned turn's markers (``GUEST_KEYS``) from *ctx*, a copy
    of an origin a derived run or turn is being built from, and return it."""
    for key in GUEST_KEYS:
        ctx.pop(key, None)
    return ctx


def task_delivery_marker(delivery: "TgAddress | None") -> dict:
    """The origin entry a task's launcher stamps: *delivery*, the task's
    birth-time destination, or ``None`` for a task that posts nothing."""
    return {TASK_DELIVERY_KEY: None if delivery is None else delivery.to_json()}


def carry_task_delivery(src: Mapping) -> dict:
    """*src*'s task delivery, to spread into an origin derived from it, beside
    :func:`carry_route`: the key copied as it is (``None`` included), or
    nothing when *src* is not a task's origin."""
    return {k: src[k] for k in TASK_KEYS if k in src}


def carry_task_proof(src: Mapping) -> dict:
    """*src*'s task proof, to spread into an origin derived from it: the
    operator-task mark only when it is the literal ``True``, the owner's pass
    count only when it is an int of 1 or more. Anything else is dropped."""
    out: dict = {}
    if src.get(OPERATOR_TASK_KEY) is True:
        out[OPERATOR_TASK_KEY] = True
    n = src.get(OWNER_PASS_KEY)
    if isinstance(n, int) and not isinstance(n, bool) and n >= 1:
        out[OWNER_PASS_KEY] = n
    return out


def task_delivery(origin: Mapping) -> "tuple[bool, TgAddress | None]":
    """``(is_task, delivery)`` read from *origin*: ``(False, None)`` for an
    origin that is not a task's; otherwise ``True`` and the task's delivery.
    A value that does not decode to an address is ``None``: the task posts
    nothing rather than somewhere guessed."""
    from channels.tg_address import AddressError, TgAddress
    if not isinstance(origin, Mapping) or TASK_DELIVERY_KEY not in origin:
        return False, None
    raw = origin[TASK_DELIVERY_KEY]
    if raw is None:
        return True, None
    try:
        return True, TgAddress.from_json(raw)
    except AddressError:
        return True, None


def route_context(origin: Mapping) -> dict:
    """A delivery context carrying nothing but *origin*'s route: for a send
    whose destination is the route's operator chat and must not be taken from
    any caller-supplied field of the origin."""
    return carry_route(origin)


def sanitize_external_context(ctx: dict | None) -> dict:
    """Return a copy of *ctx* with every reserved provenance key removed.

    ``None``, any falsy value, or a non-dict normalizes to ``{}`` — the
    value under ``"context"`` is caller-controlled on every ingress that
    passes it here (SSE body, WS utterance frame, /invoke payload), and a
    truthy non-dict used to crash the handler on ``.items()`` (#287). The
    input dict is never mutated — callers may still hold a reference to it.
    """
    if not isinstance(ctx, dict) or not ctx:
        return {}
    return {k: v for k, v in ctx.items() if k not in RESERVED_CONTEXT_KEYS}


def scheduled_delivery_markers(
    channel: str | None, epoch: str | None = None, *, note: str = "",
) -> dict:
    """The context markers a TIME-BASED scheduled dispatch stamps (#485).

    Both sites that fire a resident's own schedule — the scheduler
    (``trigger_registry``) and the overdue reminder sweep (``reminders``) —
    call THIS, so the eligibility rule has one home. Two sites deciding
    separately is how a reminder ends up able to send an invoice when Casa
    happened to be up at the due moment and unable to when it was not.

    Only the telegram channel gets the marker: it is the only channel with an
    operator DM to deliver into. Everything else — voice, an unset channel —
    returns empty and behaves exactly as before.

    Deliberately NOT stamped here: any operator identity. The marker says
    "Casa's own schedule fired this"; who the operator IS is resolved at the
    point of use from the live configuration, so a stale or since-changed id
    can never be delivered to.

    ``epoch`` (#573) is the caller's trigger-lifecycle epoch for this trigger
    (``scheduled_asks.epoch_for(role, label)`` — an opaque string compared only
    for equality). It rides along so ``ask_user`` can refuse
    to raise a keyboard for a trigger that was removed or rewritten after this
    turn was dispatched. Omitted (``None``) it is simply absent, which every
    consumer tolerates — a turn without one is a turn nothing can revoke.
    """
    # #1038: the reminder's resolved disclosure (``TriggerSpec.output_note`` /
    # the raw entry's ``output_note``) rides as ``_inherited_note`` — ONE place
    # for both dispatch sites, for the same reason the marker below has one.
    # Unlike the delivery marker it is not about WHERE the turn may deliver,
    # so it rides whatever channel the trigger names. Absent when nothing is
    # owed, so an ordinary trigger is unchanged.
    markers: dict = {"_inherited_note": note} if note else {}
    if channel != "telegram":
        return markers
    markers["_scheduled_delivery"] = True
    if epoch is not None:
        markers["_scheduled_epoch"] = epoch
    return markers


def strict_positive_id(v: object) -> int | None:
    """Coerce *v* to a strictly-positive int, or ``None`` if malformed.

    Accepts a real ``int`` (excluding ``bool`` — a ``bool`` subclasses
    ``int`` in Python but is never a legitimate chat/user id) or a
    pure-digit ``str``. Anything else (float, ``Mock``, non-digit string,
    zero, negative) returns ``None``.
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v > 0 else None
    if isinstance(v, str) and v.isdigit():
        n = int(v)
        return n if n > 0 else None
    return None


@dataclass(frozen=True)
class Provenance:
    """The classified shape of the current turn.

    ``transport``: "dm" (a direct 1:1 Telegram message), "button" (a
    synthetic turn replaying an inline-button answer), "setup" (the turn
    Casa itself dispatches to run a plugin's setup tool, addressed to the
    configured operator's chat — #1015), or "other" (anything else — voice,
    webhook, group traffic, malformed/missing ids, ...). A line Casa itself
    writes into a role's main (``synthetic: "tree_note"``,
    ``role_tree.note_message``) is "other" too: it comes from Casa, not from
    Telegram, and no person wrote it. So is the record of every turn in a
    main that nobody of Casa's started, which is built as that of such a
    line.

    ``execution``: "direct" (the resident handling its own turn),
    "delegated" (a specialist/executor running on behalf of a different
    role via delegate_to_agent), or "engagement" (running inside a bound
    engagement — takes priority over the delegated check).
    """

    transport: str
    execution: str


def turn_provenance() -> Provenance:
    """Classify the transport and execution role of the CURRENT turn.

    Reads ``agent.origin_var`` and ``tools.engagement_var`` — both lazily
    imported here to keep this module leaf-level (see module docstring).
    A missing/unset origin classifies as ``Provenance("other", "direct")``.
    """
    import agent as agent_mod
    import tools as tools_mod

    origin = agent_mod.origin_var.get(None) or {}

    transport = "other"
    if (
        origin.get("message_type") == "channel_in"
        and origin.get("channel") == "telegram"
        and origin.get("source") == "telegram"
        and strict_positive_id(origin.get("chat_id")) is not None
        and strict_positive_id(origin.get("user_id")) is not None
    ):
        marker = origin.get("synthetic")
        if marker is None:
            transport = "dm"
        elif marker == "button":
            transport = "button"
        elif marker in CASA_PLUGIN_TURN_TARGETS:
            transport = "setup"
        elif marker == "continuation":
            # browser executor §5.4: Casa's continuation of a plugin's run,
            # rebuilt from its binding (plugin_continuations) — the operator's
            # grant identity, no operator words
            transport = "continuation"
        # any other marker value falls through, leaving transport "other".
        # ``tree_note`` never gets this far: its source is Casa.

    if tools_mod.engagement_var.get(None) is not None:
        execution = "engagement"
    elif origin.get("execution_role") != origin.get("role"):
        execution = "delegated"
    else:
        execution = "direct"

    return Provenance(transport=transport, execution=execution)
