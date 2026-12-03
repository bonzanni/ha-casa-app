"""Browser executor §5.3–§5.6 (Plan 3 C1, C2, C3, C8, C9): what a plugin's own
code asks Casa while one of its declared tools runs.

A plugin tool declares ``"callsCasa": true`` in its ``casa.resultContract``
entry. When such a call is admitted (``result_broker.make_plugin_admission_hook``)
Casa records it here with the facts of the turn it runs in: the grant identity
(the operator and chat), the operator's own words for the turn
(``handoff.operator_words``), the chain of requesters and the turn's binding, if
it is a continuation. A turn with no grant identity — voice, a webhook, a
schedule, a sender who is not the operator — has the call denied before it runs.

During the call the plugin's code, never its model, presents its session's
broker client id on the internal socket, and names the call it serves in the
body member ``"tool_use_id"`` (the id the tool call itself carries). The call is
found by the two together. A body with no ``"tool_use_id"`` (a plugin version
that does not send one) is served the client's only recorded call, and refused
when there are two (the deposit route's rule):

* ``POST /internal/broker/requester``            (C1) — whom the call serves.
* ``POST /internal/broker/run-admission``        (C2) — run admission (every
  request is admitted at once, ``run_admission``).
* ``POST /internal/broker/run-admission-status`` (C3) — a request's state.
* ``POST /internal/broker/continue``             (C8) — queue a continuation turn.
* ``POST /internal/broker/delivery-status``      (C9) — a delivered slot's outcome.
* ``POST /internal/broker/action-judgement``     — the check of one browsing
  action (``action_judgement``).
* ``POST /internal/broker/pad``                  — put text into the conversation's
  pad, or read it back, with no model in between (``scratchpad``); in a role's
  main session, into the pad of whoever made the call the request names.

The record is forgotten at the call's PostToolUse / PostToolUseFailure, or
after ``OPERATOR_CALL_CAP_S``. The operator question Casa itself posts
(``post_question``, the configurator's restart card) is Casa's keyboard,
answered by a tap that runs no turn."""
from __future__ import annotations

import dataclasses
import logging
import threading
import time
import uuid
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

OPERATOR_CALL_CAP_S = 3600.0
RUN_REF_MAX = 64
CONTINUE_REASONS = ("operator_answer", "next_run", "sweep")
# The internal app's body limit: a judgement carries a page's picture (2 MiB decoded, base64)
# beside its packet (512 KiB, up to three times that JSON-escaped), over aiohttp's default
# 1 MiB, which reads as ``bad_json``.
INTERNAL_MAX_BODY_BYTES = 6 * 1024 * 1024


@dataclasses.dataclass
class OperatorCall:
    client_id: str
    tool_use_id: str
    tool_name: str
    role: str
    plugin: str                         # the plugin segment of the tool
    identity: Any                       # authz_grants.GrantIdentity
    operator_words: "str | None"
    chain: tuple
    requester: str
    turn_key: str                       # one binding per (plugin, turn)
    binding_ref: "str | None"           # set on a continuation turn
    origin: dict
    opened_at: float
    # the worker (a sub-agent of the session) that made the call, by the hook
    # input's ``agent_id``; None: the session itself
    agent_id: "str | None" = None
    capped: bool = True                 # forgotten after OPERATOR_CALL_CAP_S


class OperatorCalls:
    """Thread-safe, memory-only record of the in-flight ``callsCasa`` calls;
    restart-losing by construction, like the reference store."""

    def __init__(self, *, now: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._now = now
        self._calls: dict[tuple[str, str], OperatorCall] = {}
        # A main's client: every call id it has opened a record under, and those
        # it opened a second time. Kept until the client closes.
        self._seen: dict[str, set[str]] = {}
        self._reused: dict[str, set[str]] = {}

    def _sweep_locked(self) -> None:
        now = self._now()
        for key, call in list(self._calls.items()):
            if call.capped and call.opened_at + OPERATOR_CALL_CAP_S <= now:
                del self._calls[key]

    def open(self, *, client_id: str, tool_use_id: str, tool_name: str, role: str,
             plugin: str, identity: Any, origin: dict,
             agent_id: "str | None" = None, capped: bool = True) -> OperatorCall:
        from handoff import child_chain, operator_words, requester_of
        # The chain ends with the agent making the call (``role``). A delegated
        # run's origin already carries it.
        chain = child_chain(origin, role)
        binding = origin.get("_binding_ref")
        call = OperatorCall(
            client_id=client_id, tool_use_id=tool_use_id, tool_name=tool_name,
            role=role, plugin=plugin, identity=identity,
            operator_words=operator_words(origin), chain=chain,
            requester=requester_of(chain),
            turn_key=str(origin.get("_delegation_id") or origin.get("cid") or ""),
            binding_ref=binding if isinstance(binding, str) else None,
            origin={k: v for k, v in origin.items()
                    if isinstance(v, (str, int, float, bool, type(None)))},
            opened_at=self._now(), agent_id=agent_id, capped=capped)
        with self._lock:
            self._sweep_locked()
            if not capped:
                # A main's session, whose records are closed with its client
                # (``close_client``): an id it opens twice names two calls
                # from then on (:meth:`reused`).
                seen = self._seen.setdefault(client_id, set())
                if tool_use_id in seen:
                    self._reused.setdefault(client_id, set()).add(tool_use_id)
                seen.add(tool_use_id)
            self._calls[(client_id, tool_use_id)] = call
        return call

    def close(self, client_id: str, tool_use_id: str) -> None:
        with self._lock:
            self._calls.pop((client_id, tool_use_id), None)

    def close_agent(self, client_id: str, agent_id: "str | None") -> int:
        """Close every record of *client_id* that the worker *agent_id* opened
        (``None``: the calls the session made itself). Returns how many."""
        return self._close_where(
            lambda call: call.client_id == client_id and call.agent_id == agent_id)

    def close_client(self, client_id: str) -> int:
        """Close every record of *client_id*, and forget the ids it opened.
        Returns how many records."""
        with self._lock:
            self._seen.pop(client_id, None)
            self._reused.pop(client_id, None)
        return self._close_where(lambda call: call.client_id == client_id)

    def _close_where(self, closes: Callable[[OperatorCall], bool]) -> int:
        with self._lock:
            keys = [key for key, call in self._calls.items() if closes(call)]
            for key in keys:
                del self._calls[key]
        return len(keys)

    def reused(self, client_id: str, tool_use_id: str) -> bool:
        """Whether *client_id*, a main's client, has opened a record under
        *tool_use_id* more than once in its life: a request that names that
        id may then be either call's."""
        with self._lock:
            return tool_use_id in self._reused.get(client_id, ())

    def find(self, client_id: str, tool_use_id: "str | None" = None
             ) -> "tuple[OperatorCall | None, str | None]":
        """The record of the call *tool_use_id* of *client_id*; with no id,
        the client's only record (two are ``ambiguous_call``)."""
        with self._lock:
            self._sweep_locked()
            if tool_use_id is not None:
                call = self._calls.get((client_id, tool_use_id))
                return (call, None) if call is not None else (None, "no_call_in_flight")
            matches = [c for (cid, _), c in self._calls.items() if cid == client_id]
        if not matches:
            return None, "no_call_in_flight"
        if len(matches) > 1:
            return None, "ambiguous_call"
        return matches[0], None


CALLS = OperatorCalls()


def is_configured_operator(chat_id: Any, operator_id: Any) -> bool:
    """Is (chat, user) the operator as configured NOW (the Telegram channel's
    one operator rule, ``authz_grants._live_operator_identity``)? False with
    no configured operator (accept-all) or no channel up."""
    from authz_grants import _live_operator_identity
    live = _live_operator_identity()
    try:
        return live is not None and live == (int(chat_id), int(operator_id))
    except (TypeError, ValueError):
        return False


def binding_for(call: OperatorCall):
    """C1's binding: the continuation's own on a continuation turn, else the
    one minted for this plugin and this turn."""
    from plugin_bindings import BINDINGS
    if call.binding_ref is not None:
        b = BINDINGS.get(call.binding_ref, plugin=call.plugin,
                         operator_id=call.identity.operator_id)
        if b is not None:
            return b
    return BINDINGS.for_turn(plugin=call.plugin, turn_key=call.turn_key,
                             identity=call.identity, chain=call.chain, origin=call.origin)


def call_target(call: OperatorCall) -> "tuple[Any, int]":
    """The endpoint and bot id the call's binding resolves to — the
    continuation's own binding, else the one a binding minted for this turn
    would name (``plugin_bindings.binding_target``: the call's delivery, or
    its route when the call posts nothing) — read now, without minting one.
    Raises ``plugin_bindings.ChannelUnavailable`` when there is none to read."""
    from plugin_bindings import (
        BINDINGS, binding_target, delivery_target, route_of, route_target)
    if call.binding_ref is not None:
        b = BINDINGS.get(call.binding_ref, plugin=call.plugin,
                         operator_id=call.identity.operator_id)
        if b is not None:
            return binding_target(b)
    delivery = getattr(call.identity, "delivery", None)
    if delivery is not None:
        return delivery_target(delivery)
    return route_target(route_of(call.origin, call.identity))


def requester_facts(call: OperatorCall) -> dict:
    b = binding_for(call)
    return {"binding_ref": b.ref, "requester_id": b.requester,
            "requester_kind": b.requester_kind, "chain": list(b.chain)}


# ---------------------------------------------------------------------------
# Casa's own operator question (the configurator's restart card)
# ---------------------------------------------------------------------------

async def post_question(*, endpoint: Any, identity: Any, role: str, text: str,
                        options: list[str], timeout_s: float,
                        on_settle: Callable[[dict], Awaitable[None]],
                        chat_id: "int | None" = None, post: Any = None) -> bool:
    """Post *text* under *role*'s name with one button per option, through
    the Telegram *endpoint* the caller resolved (Casa's own for its restart
    card), to the operator *identity* names, in *chat_id* (the identity's
    chat when not given). In *role*'s own
    chat the name is left out: the chat is the agent. The question's record
    keeps *role*, the agent it is asked for, and the address it was delivered
    at, as every card's does. ``on_settle`` runs
    once with the outcome — ``{"outcome":
    "answered", "choice": i}``, ``no_answer`` at the timeout or
    ``cancelled``. Returns whether the keyboard landed. Detached: the caller
    does not wait. Only that operator can answer, on that bot (the
    resident-ask handler's actor and bot checks).

    The question's lane and its stored bot are the endpoint's bot id, read
    before anything is registered; an endpoint with no id yet posts nothing
    and returns False, as a failed post does.

    The settled card keeps no buttons. An answered outcome is also given the
    card's ``message_id``, its ``address`` and its settled ``text``.

    ``post``: the post record the landed question is filed under (a task's
    question is filed under that task, so a reply to it reaches the task).
    """
    from channels.tg_address import EndpointNotReady, TgAddress, scope as lane_scope
    from result_broker import label_at, named_head
    from verdict_broker import BROKER

    channel = endpoint
    if channel is None or identity is None:
        return False
    try:
        bot_id = channel.bot_id
    except EndpointNotReady:
        logger.warning("operator question not posted: the bot has no id yet")
        return False
    chat_id = identity.chat_id if chat_id is None else chat_id
    operator_id = identity.operator_id
    body, entities = named_head(label_at(role, channel), text)
    rid = uuid.uuid4().hex
    scope = lane_scope("ask", bot_id, chat_id)
    req, _ = BROKER.register(
        namespace="resident_ask", scope=scope, request_id=rid, timeout_s=timeout_s,
        detached=True, meta={"options": list(options), "chat_id": chat_id,
                             "bot_id": bot_id, "operator_id": operator_id,
                             "kind": "casa_question", "_scope": scope,
                             # the agent the question is asked for, and where it was
                             # delivered, as every card records them
                             "role": role, "delivery": TgAddress(bot_id, int(chat_id))})

    async def _post():
        return await channel.deliver_operator_question(chat_id, body, list(options), rid,
                                                       post=post, entities=entities)

    def _finish_factory(message_id: int):
        async def _finish(outcome: dict) -> None:
            answered = outcome.get("outcome") == "answered"
            if answered:
                choice = int(outcome["option_index"])
                shown = f"{body}\n\n☑ {options[choice]}"
            else:
                import ask_retirement
                shown = ask_retirement.retired_body(
                    body, outcome.get("outcome"), outcome.get("reason"))
            try:
                await channel.edit_dm_message(chat_id, message_id, shown)
            finally:
                # the answer is settled whether or not the card could be edited
                await on_settle({"outcome": "answered", "choice": choice,
                                 "message_id": message_id,
                                 "address": TgAddress(bot_id, int(chat_id), message_id),
                                 "text": shown}
                                if answered else {"outcome": str(outcome.get("outcome")
                                                                 or "cancelled")})
        return _finish

    await BROKER.ensure_posted(req, _post, _finish_factory)
    return "message_id" in req.meta


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------

def _reply(payload: dict):
    from aiohttp import web
    return web.json_response(payload)


async def _found(request) -> "tuple[OperatorCall | None, dict, str | None]":
    """The call in flight the body names (its client and, when it sends one, its
    ``tool_use_id``), the body, and the error code if none."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return None, {}, "bad_json"
    client = body.get("client")
    if not isinstance(client, str) or not client:
        return None, body, "bad_client"
    tool_use_id = body.get("tool_use_id")
    if tool_use_id is not None and not isinstance(tool_use_id, str):
        return None, body, "bad_tool_use_id"
    call, err = CALLS.find(client, tool_use_id)
    return call, body, err


async def _call_and_body(request) -> "tuple[OperatorCall | None, dict, Any]":
    call, body, err = await _found(request)
    return call, body, (None if call is not None else _reply({"error": err}))


def build_requester_handler():
    """C1 ``{"client", "tool_use_id"?}`` ⇒ ``{"binding_ref", "requester_id",
    "requester_kind", "chain"}``. Nothing in the body names a requester; Casa
    reads the call."""
    async def handler(request):
        call, _body, bad = await _call_and_body(request)
        if call is None:
            return bad
        return _reply(requester_facts(call))
    return handler


def build_run_admission_handler():
    """C2 ``{"client", "tool_use_id"?, "request_key", "runs"}`` ⇒ ``{"status":
    "admitted", "admissions", …}`` | ``{"status": "refused", "reason"}`` (nowhere
    to post) | ``{"error"}``; every answer carries ``request_key``. A replayed key
    returns its first answer, which for a request an earlier Casa stored can also
    be ``confirmation_pending``, ``declined`` or ``expired``."""
    async def handler(request):
        call, body, bad = await _call_and_body(request)
        if call is None:
            return bad
        import run_admission
        key = body.get("request_key")
        if (not isinstance(key, str) or not 0 < len(key) <= run_admission.REQUEST_KEY_MAX
                or not key.isprintable()):
            return _reply({"error": "bad_request_key"})
        runs, err = run_admission.validate_runs(body.get("runs"))
        if err:
            return _reply({"error": err})
        return _reply(await run_admission.request_admission(call, runs, key))
    return handler


def build_run_admission_status_handler():
    """C3 ``{"client", "tool_use_id"?, "confirmation_id"}`` ⇒ the request's state."""
    async def handler(request):
        call, body, bad = await _call_and_body(request)
        if call is None:
            return bad
        import run_admission
        return _reply(run_admission.confirmation_status(call, body.get("confirmation_id")))
    return handler


def build_continue_handler():
    """C8 ``{"client", "tool_use_id"?, "binding_ref", "run_ref", "reason"}`` ⇒
    ``{"status": "queued"|"already_queued"}`` | ``{"error"}``
    (``channel_unavailable`` while the binding's bot has no id yet)."""
    async def handler(request):
        call, body, bad = await _call_and_body(request)
        if call is None:
            return bad
        from plugin_bindings import BINDINGS
        run_ref, reason = body.get("run_ref"), body.get("reason")
        if (not isinstance(run_ref, str) or not 0 < len(run_ref) <= RUN_REF_MAX
                or not run_ref.isprintable()):
            return _reply({"error": "bad_run_ref"})
        if reason not in CONTINUE_REASONS:
            return _reply({"error": "bad_reason"})
        binding = BINDINGS.get(body.get("binding_ref"), plugin=call.plugin,
                               operator_id=call.identity.operator_id)
        if binding is None:
            return _reply({"error": "unknown_binding"})
        import plugin_continuations
        from plugin_bindings import ChannelUnavailable
        try:
            status = plugin_continuations.CONTINUATIONS.request(binding, run_ref, reason)
        except ChannelUnavailable:
            # the binding's bot has no id yet: nothing is queued; the plugin's
            # next request, or the driver sweep, finds the run again
            return _reply({"error": "channel_unavailable"})
        return _reply({"status": status})
    return handler


def build_delivery_status_handler():
    """C9 ``{"client", "tool_use_id"?, "reference"}`` ⇒ ``{"status", "repeat"}``."""
    async def handler(request):
        call, body, bad = await _call_and_body(request)
        if call is None:
            return bad
        import result_broker
        return _reply(result_broker.DELIVERY_OUTCOMES.status(
            body.get("reference"), plugin=call.plugin,
            operator_id=call.identity.operator_id,
            artifact_id=call.identity.artifact_id))
    return handler


def build_action_judgement_handler():
    """``{"client", "tool_use_id"?, "kind", "packet", "spec_digest", "picture"?}`` ⇒
    ``{"verdict", "packet_sha256", "latency_ms"}`` | ``{"error"}`` (``bad_kind``,
    ``bad_packet``, ``bad_digest``, ``check_unavailable``). The packet is the
    app's JSON text as a string; the picture, base64 PNG, is outside its digest; the
    words come from the call's plugin and operator, never the body."""
    async def handler(request):
        call, body, bad = await _call_and_body(request)
        if call is None:
            return bad
        import action_judgement
        return _reply(await action_judgement.judge(
            call, body.get("kind"), body.get("packet"), body.get("spec_digest"),
            picture=body.get("picture")))
    return handler


_PAD_REFUSALS = {
    "bad_json": "The body is one JSON object.",
    "bad_client": "client is the session's broker client id.",
    "bad_tool_use_id": "tool_use_id is the id of the tool call this request serves, a string.",
    "no_call_in_flight": "The pad answers only during a call of this client's tool.",
    "ambiguous_call": "This client has two calls in flight; the pad answers one at a time.",
}


_PAD_UNNAMED_HELPER = ("The call in flight is a helper's; name it (tool_use_id) to reach "
                       "that helper's pad.")
_PAD_REUSED_ID = ("This client has had two calls under this tool_use_id; the pad cannot tell "
                  "which one the request serves.")


def build_pad_handler():
    """``{"client", "tool_use_id"?, "op": "write"|"append"|"read", "section", "text"?,
    "offset"?}`` ⇒ ``{"lines", "bytes"}`` (the section after a write or append) | ``{"text",
    "next"}`` (at most ``scratchpad.ROUTE_READ_CHARS`` from ``offset``) | ``{"error",
    "message"}``. The pad is the one the client's own tool reaches; the request is served
    only during a call of that client, found as every route finds it (the client and,
    when the body names one, the call's ``tool_use_id``).

    A main's client (``PadStore.serves_helpers``) has a pad for the main and one for each
    helper. There a request that names its call works on the pad of whoever made that call,
    by Casa's record of it: the helper's when the record carries a helper's id, else the
    main's. A request that names none is found as on every route and served only when the call found
    is the main's own, from the main's pad; when it is a helper's the request is refused
    (``ambiguous_call``), and so is a named request whose id the client has opened twice
    (``OperatorCalls.reused``). Every other client is served as described above."""
    async def handler(request):
        call, body, err = await _found(request)
        if call is None:
            return _reply({"error": err, "message": _PAD_REFUSALS[err]})
        import scratchpad
        client, helper = body["client"], None
        if scratchpad.PADS.serves_helpers(client):
            if body.get("tool_use_id") is None:
                if call.agent_id is not None:
                    return _reply({"error": "ambiguous_call", "message": _PAD_UNNAMED_HELPER})
            elif CALLS.reused(client, call.tool_use_id):
                return _reply({"error": "ambiguous_call", "message": _PAD_REUSED_ID})
            else:
                helper = call.agent_id
        return _reply(scratchpad.PADS.from_plugin(client, body, helper=helper))
    return handler
