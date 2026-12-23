"""Canonical argument JSON + the single-use, TTL-bound authorization
GrantStore (A:§3.3, §3.6).

This module is Part 1 of 3 for the ``ask_user`` + authorization-grants
project (v0.76.0). Later tasks EXTEND it — Task 5 adds a
``ChallengeCoordinator`` (async settlement, two latches) and Task 7 adds
``make_resident_authz_hook``/``AuthzDeps`` and ``protected_map``
consumption. Keep this file leaf-level: no imports of ``agent``/``tools``
at module scope, new sections appended below rather than interleaved, and
the ``GRANTS`` singleton kept at the very bottom of its section so later
tasks can import it without reaching into internals.

Sections, top to bottom:

1. Canonical JSON + hash (§3.6) — pure functions used both to compute the
   ``GrantKey.args_hash`` and to render the challenge message body.
2. ``GrantKey`` + ``GrantStore`` (§3.3) — a thread-safe, single-use,
   TTL-bound store of "operator approved this exact tool call" grants.
   ``GRANTS`` is the process-wide singleton.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, Callable

from channels.tg_address import CASA, AddressError, TgAddress, is_route, scope
from text_util import escape_unsafe_text, is_unsafe_text, utf16_len

if TYPE_CHECKING:  # annotation only; the runtime import stays lazy
    import approval_card

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical JSON (A:§3.6)
# ---------------------------------------------------------------------------


def canonical_args_json(tool_input: dict) -> str:
    """Render *tool_input* as canonical JSON.

    ``sort_keys=True`` gives a stable key order (recursively, for every
    nested dict), ``separators=(",", ":")`` drops the default whitespace,
    ``ensure_ascii=False`` leaves unicode unescaped, and ``allow_nan=False``
    rejects ``nan``/``inf``/``-inf`` — these cannot be rendered faithfully
    to an operator confirming a tool call, so they must never silently
    round-trip through a hash.

    Raises ``ValueError`` if *tool_input* contains a non-finite float
    (``allow_nan=False`` makes ``json.dumps`` raise ``ValueError`` for
    those) or any value ``json.dumps`` cannot serialize at all (a
    ``TypeError`` is re-raised as ``ValueError`` with a clearer message,
    so callers only need to catch one exception type).
    """
    try:
        return json.dumps(
            tool_input,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except TypeError as exc:
        raise ValueError(f"tool_input is not JSON-serializable: {exc}") from exc


def canonical_args_hash(tool_input: dict) -> str:
    """sha256 hexdigest of ``canonical_args_json(tool_input)`` (UTF-8)."""
    return hashlib.sha256(
        canonical_args_json(tool_input).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# GrantKey + GrantStore (A:§3.3)
# ---------------------------------------------------------------------------

# Grant TTL default, per the plan's Global Constraints: "grant TTL 300 s
# default; single-use".
DEFAULT_GRANT_TTL_S = 300.0

# #1049: the approve edit states the grant's window, so an identical re-ask
# inside it running without a new prompt is what the operator was told.
_GRANT_TTL_MINUTES = int(DEFAULT_GRANT_TTL_S // 60)

# #1049: how long a delegated call's approval waits for the specialist's
# delegation slot before it is handed back anyway — under the grant's TTL, so
# the continuation still arrives while the grant can serve it.
_APPROVAL_SLOT_WAIT_S = 240.0


def normalize_role(target: str) -> str:
    """Strip a plugin target's tier qualifier so it matches
    ``GrantKey.enforcement_role`` (r2-B5): plugin targets are tier-qualified
    (``"specialist:finance"``) while the enforcement role is always plain
    (``"finance"``). Already-plain input (no ``":"``) is returned unchanged.
    Used at EVERY purge/cancel call site — tools.py's plugin-lifecycle
    mutations (plugin_update/plugin_remove/plugin_unassign) and reload.py's
    per-role reload seams — so a tier-qualified target reliably invalidates
    the plain-role grants/challenges it actually governs."""
    if not isinstance(target, str):
        return target
    _, sep, role = target.partition(":")
    return role if sep else target


@dataclass(frozen=True)
class GrantKey:
    """Identifies exactly one operator-approved tool call.

    ``artifact_id`` binds the grant to the resolved plugin artifact at
    challenge time — a plugin update mid-TTL changes the artifact and
    invalidates the grant. ``enforcement_role`` is the plain role (never
    tier-qualified) that is actually allowed to consume it. ``bot_id`` is
    the bot whose chat the approval was asked in: the operator's chats with
    two bots share a chat id, and an approval given in one is not given in
    the other.
    """

    operator_id: int
    bot_id: int
    chat_id: int
    enforcement_role: str
    artifact_id: str
    tool_name: str
    args_hash: str

    def __post_init__(self) -> None:
        _require_bot_id(self.bot_id)


def _require_bot_id(bot_id: object) -> None:
    """An identity's bot is a verified bot id, never a route value."""
    if not is_route(bot_id) or bot_id == CASA:
        raise AddressError(f"not a Telegram bot id: {bot_id!r}")


@dataclass
class _Grant:
    """Internal record: when it expires, and whether it has been used."""

    expires_at: float
    used: bool = False


class GrantStore:
    """Thread-safe, single-use, TTL-bound store of operator-approved
    tool-call grants.

    A ``threading.Lock`` guards every mutation — not ``asyncio.Lock`` —
    because the SDK PreToolUse hook's thread-context relative to the
    event loop is uncertain (pinned in the plan as a load-bearing
    assumption); a real-thread concurrency test proves ``consume`` is
    genuinely serialized, not just coroutine-safe.

    ``_now`` is an injectable zero-arg clock (default ``time.monotonic``)
    so tests can drive TTL expiry deterministically without sleeping.
    """

    def __init__(self, *, _now: Callable[[], float] = time.monotonic) -> None:
        self._now = _now
        self._lock = threading.Lock()
        self._grants: dict[GrantKey, _Grant] = {}

    def mint(self, key: GrantKey, *, ttl_s: float = DEFAULT_GRANT_TTL_S) -> None:
        """Create a fresh, unused grant for *key*, replacing any live one.

        Minting always wins over whatever was there before — a stale
        unused grant, an already-consumed one, or an expired one are all
        simply overwritten with a new record.
        """
        grant = _Grant(expires_at=self._now() + ttl_s)
        with self._lock:
            self._grants[key] = grant

    def consume(self, key: GrantKey) -> bool:
        """Atomically mark *key* used and return ``True`` — exactly once.

        Returns ``False`` when no grant exists for *key*, it already
        expired, or it was already consumed. The whole check-and-mark
        happens under the lock, so N callers racing the SAME key see
        exactly one ``True``.
        """
        with self._lock:
            grant = self._grants.get(key)
            if grant is None:
                return False
            if grant.used or grant.expires_at <= self._now():
                return False
            grant.used = True
            return True

    def purge_chat(self, bot_id: int, chat_id: int) -> int:
        """Drop every grant for *chat_id* on bot *bot_id*. Returns the count
        removed. Another bot's chat with the same operator keeps its
        grants."""
        return self._purge(
            lambda k: k.bot_id == bot_id and k.chat_id == chat_id)

    def purge_role(self, role: str) -> int:
        """Drop every grant whose ``enforcement_role`` is *role*."""
        return self._purge(lambda k: k.enforcement_role == role)

    def purge_artifact(self, artifact_id: str) -> int:
        """Drop every grant whose ``artifact_id`` is *artifact_id*."""
        return self._purge(lambda k: k.artifact_id == artifact_id)

    def sweep(self) -> int:
        """Drop every grant whose TTL has passed. Returns the count
        removed. Used grants that have not yet expired are left alone —
        this is a pure TTL sweep, not a used-grant reaper."""
        now = self._now()
        return self._purge(lambda k: self._grants[k].expires_at <= now)

    def _purge(self, predicate: Callable[[GrantKey], bool]) -> int:
        with self._lock:
            matched = [k for k in self._grants if predicate(k)]
            for k in matched:
                del self._grants[k]
            return len(matched)


# Process-wide singleton. Later tasks (the ask_user tool's /new purge, the
# PreToolUse authz hook's consume, plugin/reload lifecycle purges, and the
# casa_core.py hourly sweep job) all import THIS instance.
GRANTS = GrantStore()


# #1049: delegations whose protected call raised a DM approval challenge. A
# sync delegation that outlives its 60 s wait ends in a completion
# NOTIFICATION, and the resident turn Casa builds from it runs at an origin no
# grant can serve — retrying the call there is refused, and the resident then
# told the operator to send it "fresh" while their approval was still live.
# The notification turn reads this record and tells the resident to leave the
# call to the approval's own continuation. In-process and advisory (a restart
# loses it along with every grant); capped because a delegation that returned
# in time never produces a notification to take its entry.
# #1626: one delegation may raise several cards, so each delegation keeps the
# request ids of the challenges it awaits; a card that is not shown takes back
# only its own, and the delegation awaits approval while any is left.
_AWAITING_APPROVAL_CAP = 256
_AWAITING_APPROVAL: dict[str, set[str]] = {}


def note_delegation_awaiting_approval(
        delegation_id: str, request_id: str = "") -> None:
    if not delegation_id:
        return
    rids = _AWAITING_APPROVAL.pop(delegation_id, set())
    rids.add(request_id)
    _AWAITING_APPROVAL[delegation_id] = rids
    while len(_AWAITING_APPROVAL) > _AWAITING_APPROVAL_CAP:
        del _AWAITING_APPROVAL[next(iter(_AWAITING_APPROVAL))]


def forget_delegation_awaiting_approval(
        delegation_id: str, request_id: str = "") -> None:
    rids = _AWAITING_APPROVAL.get(delegation_id)
    if rids is None:
        return
    rids.discard(request_id)
    if not rids:
        del _AWAITING_APPROVAL[delegation_id]


def take_delegation_awaiting_approval(delegation_id: str) -> bool:
    """True exactly once for a delegation noted above."""
    if not delegation_id or delegation_id not in _AWAITING_APPROVAL:
        return False
    del _AWAITING_APPROVAL[delegation_id]
    return True


# ---------------------------------------------------------------------------
# ChallengeCoordinator (A:§3.4) — Part 2 (Task 5)
# ---------------------------------------------------------------------------
#
# The coordinator is the single owner of the authorization-challenge
# lifecycle: it renders + size-validates the challenge, atomically registers
# ONE broker record per (full) GrantKey, drives the keyboard post on an owned
# background task, installs the authz finish hook, and reaps its own entry
# once BOTH the request future and the setup task have settled. It is
# LOOP-CONFINED — every entry point is called from a hook coroutine on the
# agent's event loop (documented invariant, NOT thread-safe) — so the
# atomic "check the dict, then register + spawn" happens with no await in
# between, and production concurrency is modelled as multiple hook coroutines
# on ONE loop.
#
# This section keeps ``authz_grants.py`` leaf-level: the broker singleton is
# resolved lazily by name (``verdict_broker.BROKER``) so tests can substitute
# it, and the Telegram endpoint that posts is passed in as a duck-typed
# ``channel`` object (``post_dm_keyboard`` / ``edit_dm_message`` /
# ``_dispatch_button_continuation``) — the only Telegram import here is the
# leaf-level address module.

# Challenge message size ceiling (plan Global Constraints): a rendered
# challenge body longer than this is REFUSED rather than posted (Telegram's
# hard message cap is 4096 UTF-16 units; 3900 leaves headroom for the keyboard
# + envelope). #328: measured in UTF-16 units via ``text_util.utf16_len``.
_CHALLENGE_MAX_CHARS = 3900

# Challenge TTL. Was 120 s (plan Global Constraints); raised to 600 s (#498):
# two minutes assumed the operator was watching the chat when the ask landed —
# a missed keyboard forced a fresh chat turn to re-run the delegation and mint
# a new ask. The challenge is DETACHED (no turn blocks on it; approval
# dispatches a continuation), so a longer window
# holds nothing open. 600 s gives ask-class parity with trigger/callback
# consent (trigger_consent.TRIGGER_CONSENT_TTL_S) — both are operator
# decisions on a phone, and the asymmetry read as broken. The GRANT minted on
# approval keeps its own 300 s single-use TTL (DEFAULT_GRANT_TTL_S).
_CHALLENGE_TTL_S = 600.0

# #1621: how long a protected call's approval card waits for the reply of the
# turn that raised it, counted from the challenge's registration — the time
# the card takes to write is inside it. At the deadline the card is posted
# anyway, above a reply that is still to come.
CARD_HOLD_S = 20.0

# #1621: Casa's line when a card that waited for the turn's reply could not be
# shown after all. The hook had already answered as for a posted card, so the
# words after the call were withheld: without this the operator would be left
# with neither a card nor an explanation.
_CARD_NOT_SHOWN = "The approval request could not be shown — ask again."

# #1802: what the agent a decision would have gone to reads when nobody
# answered its card in time: a line of Casa's own in its conversation, bound to
# the one call as the approval and the denial are. Whether and how to tell the
# operator is the agent's; raising the same card again is not.
_EXPIRED_LINE = (
    "[authorization expired]: nobody answered the approval request in time, so "
    "{role} calling {tool} with these arguments did not run:\n{args}\n"
    "The person does not see what you write here. Unless the conversation "
    "since shows they no longer want it, tell them in one short line with "
    "send_message that it was not approved in time and did not run; you may "
    "offer to ask again. Do not make the call again unless they ask for it."
)


def short_tool_name(tool_name: str) -> str:
    """The operator-facing short form of *tool_name*: the segment after the
    LAST ``__`` when the name is MCP-namespaced
    (``mcp__plugin_<p>_<s>__<tool>`` -> ``<tool>``), else *tool_name*
    unchanged. Purely syntactic — works for ANY tool name, MCP or not, and
    for names with exactly one ``__`` too. B8 note: this is display-only —
    the FULL name is still carried verbatim elsewhere in the challenge/
    continuation text (see ``render_challenge_message`` / the finish hook).
    """
    if "__" in tool_name:
        return tool_name.rsplit("__", 1)[-1]
    return tool_name


# -- W2 challenge-renderer helpers ------------------------------------------
#
# Display-name render-time guard bound: a ``cfg.character.name`` longer than
# this (or empty / UNSAFE-TEXT) falls back to the role string — a render-time
# fallback, NEVER a validation error (character.yaml is operator-owned config
# and must not brick a reload). 64 is ACCEPTED; 65 falls back (boundary).
_DISPLAY_NAME_MAX = 64

# Interpolated summary-value handling: a STRING value longer than this is
# ellipsized to 77 + '…'; exactly 80 passes untouched (boundary).
_SUMMARY_VALUE_MAX = 80
_SUMMARY_ELLIPSIS_BODY = 77
_SUMMARY_ELLIPSIS = "…"

# A summary placeholder is EXACTLY ``{identifier}`` where identifier matches
# this (Python-identifier-ish); ANY other brace syntax ⇒ fail-safe fallback.
_SUMMARY_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _resolve_display_name(name: "str | None", role: str) -> str:
    """Render-time guard (W2): return *name* when it is a safe, non-empty,
    ≤ ``_DISPLAY_NAME_MAX``-char display name; otherwise fall back to *role*.
    Never raises — the character schema permits arbitrary non-empty strings, so
    the guard runs at render time and a bad name simply degrades to the role."""
    if not name or len(name) > _DISPLAY_NAME_MAX or is_unsafe_text(name):
        return role
    return name


def _render_summary_value(val: Any) -> "str | None":
    """Render ONE canonical-arg value for summary interpolation, or ``None`` to
    signal fallback. SCALARS ONLY (str/int/float/bool). ``bool`` renders
    ``true``/``false`` to match the canonical JSON (never ``True``/``0``);
    numbers render via ``json.dumps`` so they match the binding block exactly.
    STRING values that are UNSAFE-TEXT or brace-bearing ⇒ ``None`` (the
    no-leftover-braces guarantee applies to the FINAL output); > 80 chars ⇒ a
    successful ellipsis (77 + '…'); exactly 80 passes untouched."""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return json.dumps(val)
    if isinstance(val, str):
        if is_unsafe_text(val) or "{" in val or "}" in val:
            return None
        if len(val) > _SUMMARY_VALUE_MAX:
            return val[:_SUMMARY_ELLIPSIS_BODY] + _SUMMARY_ELLIPSIS
        return val
    return None


def _interpolate_summary(template: str, args: dict) -> "str | None":
    """Fail-safe literal substitutor (deliberately NOT ``str.format`` — Sol
    r1-3). Scan for ``{identifier}`` tokens and replace each with its scalar
    canonical-arg value. Returns the interpolated string, or ``None`` when the
    caller must fall back to the v0.77 headline.

    ANY of the following ⇒ ``None``: a lone/unmatched ``{`` or ``}``; an
    escaped ``{{`` / ``}}``; a conversion (``{x!r}``), format spec
    (``{x:>10}``), indexing (``{x[0]}``), or attribute access (``{x.y}``); a
    placeholder that does not resolve to a key; a non-scalar / unsafe /
    brace-bearing value; or ANY leftover brace in the final output."""
    out: list[str] = []
    i = 0
    n = len(template)
    while i < n:
        ch = template[i]
        if ch == "}":
            return None  # lone/unmatched (or escaped '}}') closing brace
        if ch == "{":
            j = template.find("}", i + 1)
            if j == -1:
                return None  # unmatched '{'
            inner = template[i + 1:j]
            if _SUMMARY_IDENT_RE.fullmatch(inner) is None:
                # '{{', '{}', '{x!r}', '{x:>10}', '{x[0]}', '{x.y}', '{a{b}' …
                return None
            if inner not in args:
                return None  # placeholder does not resolve
            rendered = _render_summary_value(args[inner])
            if rendered is None:
                return None  # non-scalar / unsafe / brace-bearing value
            out.append(rendered)
            i = j + 1
            continue
        out.append(ch)
        i += 1
    result = "".join(out)
    if "{" in result or "}" in result:
        return None  # defensive: no leftover braces in the FINAL output
    if is_unsafe_text(result):
        # Belt-and-suspenders: the template is UNSAFE-TEXT-validated at install
        # time (W1), but a control/bidi codepoint from the template text itself
        # (never from a value — those are pre-checked) must still never render.
        return None
    return result


def _interpolated_summary_or_none(
    summary: "str | None", canonical_json: str,
) -> "str | None":
    """Parse ``canonical_json`` back into the canonical args and interpolate
    *summary* against them (``None`` when there is no summary, the JSON is not
    a top-level object, or interpolation fails). The args come from the SAME
    canonical string shown in the binding block, so the sentence can never
    disagree with the exact-action block."""
    if not summary:
        return None
    try:
        args = json.loads(canonical_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(args, dict):
        return None
    return _interpolate_summary(summary, args)


def _first_sentence(text: "str | None") -> "str | None":
    """The first sentence of *text* (up to its first ". " or line break)."""
    if not isinstance(text, str) or not text.strip():
        return None
    head = text.strip().split("\n", 1)[0]
    end = head.find(". ")
    return head[:end + 1] if end >= 0 else head


def _fallback_summary(summary: "str | None", canonical_json: str,
                      description: "str | None") -> "str | None":
    """The plugin's own one-line description of a call, for the fallback
    card: its manifest summary (interpolated when that works cleanly, else
    the template as written), else the first sentence of the tool's listed
    description, else None."""
    if summary:
        return _interpolated_summary_or_none(summary, canonical_json) or summary
    return _first_sentence(description)


def _schema_order(schema: object) -> "list[str]":
    """The top-level argument names in the order the tool's listed input
    schema declares them (display only), or none."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    return list(props) if isinstance(props, dict) else []


# -- #1791: the names a protected call carries, against the listed schema -----
#
# A tool's MCP server drops an argument its input schema does not declare
# (pydantic ignores unknown fields), and the call still succeeds. The check
# below is a positive rule: it answers "checked" only for what it fully
# models -- "#/$defs/<Name>" references, typed objects and arrays, typed scalars of the
# supplied type, nullable or scalar unions -- and "not checked" for anything
# else, which the card then says. It is about NAMES: a value the tool's own
# validation converts on the way in is shown as the agent sent it.

UNCHECKED_NOTE = (
    "Casa could not check these details against the tool's own list of "
    "arguments, so it may ignore some of them.")

_CHECK_DEPTH_MAX = 20
_CHECK_VISIT_MAX = 10_000
_CHECK_REF_HOPS_MAX = 32
# Keywords that never change which names or values reach the tool.
_CHECK_ANNOTATIONS = frozenset({
    "title", "description", "default", "examples", "deprecated", "readOnly",
    "writeOnly", "$schema", "$id", "$comment", "$defs", "definitions", "format",
    "enum", "const", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "multipleOf", "minLength", "maxLength", "pattern", "minItems", "maxItems",
    "uniqueItems", "required", "minProperties", "maxProperties"})
_CHECK_SCALARS = frozenset({"string", "integer", "number", "boolean"})


def _json_kind(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "object" if isinstance(value, dict) else "array"


def _kind_matches(kind: str, declared: object) -> bool:
    return kind == declared or (kind == "integer" and declared == "number")


def _decodable_text(value: str) -> bool:
    """True when *value*'s text is JSON null, an array or an object: what an
    MCP server may decode before validating (FastMCP does, for a parameter
    not annotated ``str``)."""
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        return False
    return decoded is None or isinstance(decoded, (list, dict))


def _has_nested_id(root: dict) -> bool:
    """True when a node below *root* carries ``$id``."""
    stack = [v for k, v in root.items() if k != "$id"]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "$id" in node:
                return True
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False


class _ArgCheck:
    def __init__(self, root: dict) -> None:
        self.root = root
        self.found: list[tuple[str, ...]] = []
        self.unchecked = False
        self.budget = _CHECK_VISIT_MAX
        self.nested_id = _has_nested_id(root)

    def resolve(self, node: object) -> object:
        """*node* with ``$ref``s of the one form pydantic writes followed,
        ``#/$defs/<Name>`` with a plain name, and only beside annotations;
        None for any other reference, and for every reference in a schema
        that nests an ``$id`` (a resource of its own, where references mean
        something else)."""
        for _ in range(_CHECK_REF_HOPS_MAX):
            if not isinstance(node, dict) or "$ref" not in node:
                return node
            ref, defs = node["$ref"], self.root.get("$defs")
            name = ref[len("#/$defs/"):] if isinstance(ref, str) else ""
            if (not isinstance(ref, str) or not ref.startswith("#/$defs/")
                    or not name or set(name) & set("/~%") or self.nested_id
                    or set(node) - _CHECK_ANNOTATIONS - {"$ref"}
                    or not isinstance(defs, dict) or name not in defs):
                return None
            node = defs[name]
        return None

    def walk(self, value: object, node: object, path: tuple, depth: int) -> None:
        self.budget -= 1
        if self.budget < 0 or depth > _CHECK_DEPTH_MAX:
            self.unchecked = True
            return
        node = self.resolve(node)
        if not isinstance(node, dict):
            self.unchecked = True
            return
        for comb in ("anyOf", "oneOf", "allOf"):
            if comb in node:
                self.union(value, node, comb, path, depth)
                return
        declared, kind = node.get("type"), _json_kind(value)
        structural = set(node) - _CHECK_ANNOTATIONS - {"type"}
        if not isinstance(declared, str) or not _kind_matches(kind, declared):
            self.unchecked = True
        elif kind == "object":
            self.object(value, node, structural, path, depth)
        elif kind == "array":
            items = node.get("items")
            if structural - {"items"} or not isinstance(items, dict):
                self.unchecked = True
                return
            for i, child in enumerate(value):
                if self.budget < 0:
                    break
                self.walk(child, items, path + (str(i + 1),), depth + 1)
        elif structural:
            # A scalar node carries nothing but annotations; that is also
            # what keeps a decodable string checked only under a bare
            # {"type": "string"}.
            self.unchecked = True

    def object(self, value: dict, node: dict, structural: set, path: tuple,
               depth: int) -> None:
        props = node.get("properties")
        extra = node.get("additionalProperties")
        if (structural - {"properties", "additionalProperties"}
                or (props is not None and not isinstance(props, dict))
                or (props is None and extra is None)
                or not isinstance(extra, (bool, dict, type(None)))):
            self.unchecked = True
            return
        for key, child in value.items():
            if self.budget < 0:
                break
            if isinstance(props, dict) and key in props:
                self.walk(child, props[key], path + (key,), depth + 1)
            elif isinstance(extra, dict):
                self.walk(child, extra, path + (key,), depth + 1)
            elif extra is not True:
                self.found.append(path + (key,))   # absent or false: closed

    def union(self, value: object, node: dict, comb: str, path: tuple,
              depth: int) -> None:
        branches = node[comb]
        if set(node) - _CHECK_ANNOTATIONS - {comb} or not isinstance(branches, list):
            self.unchecked = True
            return
        branches = [self.resolve(b) for b in branches]
        if not all(isinstance(b, dict) for b in branches):
            self.unchecked = True
            return
        if comb == "allOf":
            if len(branches) == 1:
                self.walk(value, branches[0], path, depth + 1)
            else:
                self.unchecked = True
            return
        nulls = [b for b in branches
                 if b.get("type") == "null" and not set(b) - _CHECK_ANNOTATIONS - {"type"}]
        others = [b for b in branches if b not in nulls]
        if isinstance(value, str) and _decodable_text(value):
            self.unchecked = True      # a server may decode it into another branch
        elif value is None:
            self.unchecked = self.unchecked or not nulls
        elif len(others) == 1:
            self.walk(value, others[0], path, depth + 1)
        elif not (_json_kind(value) in _CHECK_SCALARS
                  and all(b.get("type") in _CHECK_SCALARS
                          and not set(b) - _CHECK_ANNOTATIONS - {"type"} for b in others)
                  and any(_kind_matches(_json_kind(value), b["type"]) for b in others)):
            self.unchecked = True


def _undeclared_args(args: dict, schema: object) -> "list[str] | None":
    """Names the tool would never receive, as sorted paths joined with " › "
    (list items numbered from 1), when any modelled level of *args* carries
    one: the call is refused. ``[]`` when every level of *args* is modelled
    and declared: the call is checked. ``None`` otherwise: not checked (no
    usable schema, even for a call without arguments, or a part of *args*
    the rule does not model).

    An object level without ``additionalProperties`` is closed, as one with
    ``additionalProperties: false``; ``true`` lets any name through, and a
    schema there checks the values. A string whose text is JSON null, an
    array or an object is checked only against a bare ``{"type": "string"}``,
    the one place no server decodes it."""
    if not isinstance(args, dict) or not isinstance(schema, dict):
        return None
    if not args:
        return []
    check = _ArgCheck(schema)
    check.walk(args, schema, (), 0)
    if check.found:
        return sorted(" › ".join(p) for p in check.found)
    return None if check.unchecked else []


_UNDECLARED_PATHS_MAX = 10
_UNDECLARED_PATH_CHARS = 64
_DECLARED_NAMES_MAX = 40


def _deny_undeclared(tool: str, paths: "list[str]", schema: object) -> str:
    """The instruction for a call naming arguments the tool does not take
    (#221: control flow only, nothing about the user)."""
    def name(text: str) -> str:
        text = escape_unsafe_text(text)
        if len(text) > _UNDECLARED_PATH_CHARS:
            text = text[:_UNDECLARED_PATH_CHARS - 1] + "…"
        return text

    shown = ", ".join(name(p) for p in paths[:_UNDECLARED_PATHS_MAX])
    if len(paths) > _UNDECLARED_PATHS_MAX:
        shown += ", …"
    declared = _schema_order(schema)
    listed = ", ".join(name(n) for n in declared[:_DECLARED_NAMES_MAX])
    if len(declared) > _DECLARED_NAMES_MAX:
        listed += ", …"
    return (
        f"not executed: {name(tool)} does not take {shown}, so it would never "
        f"receive {'it' if len(paths) == 1 else 'them'}. Its top-level arguments "
        f"are: {listed or '(none)'}. Call it "
        "again with the declared names; nothing was asked or approved.")


def render_challenge_message(
    *, tool_name: str, enforcement_role: str, canonical_json: str,
    summary: "str | None" = None, display_name: "str | None" = None,
) -> str:
    """Render the operator-facing challenge body (W2).

    When a plugin-declared *summary* template exists AND interpolates cleanly
    against the canonical args, the headline leads with the agent's display
    name and a plain-language sentence, then DEMOTES the exact action (the FULL
    canonical args in a fenced block) below, then the FULL tool id. Otherwise
    it falls back to the v0.77-form headline (still name-led). BOTH forms keep
    the canonical args and the complete tool id verbatim (B8); size is measured
    on THIS string (``get_or_create`` refuses over ``_CHALLENGE_MAX_CHARS``).

    *display_name* is the CURRENT ``cfg.character.name`` threaded from the
    AuthzDeps factory; it passes through ``_resolve_display_name`` (empty / >64
    / UNSAFE-TEXT ⇒ the role string). Sent WITHOUT ``parse_mode`` — there is no
    Markdown/entity escaping here (pinned by a test).

    #328: the DISPLAYED args block passes through ``escape_unsafe_text`` —
    a bidi control inside a tool-input value would otherwise reorder what the
    operator reads, approving a display that differs from the bound value.
    The escape is a JSON string escape, so the shown block still parses to
    exactly the arguments the grant binds; the BINDING (``canonical_json`` /
    ``args_hash``) is untouched. For safe input the block is byte-identical
    (B8 verbatim contract preserved)."""
    short = short_tool_name(tool_name)
    display = _resolve_display_name(display_name, enforcement_role)
    shown_json = escape_unsafe_text(canonical_json)
    interpolated = _interpolated_summary_or_none(summary, canonical_json)
    if interpolated is not None:
        return (
            "\U0001F510 Approval needed\n\n"
            f"{display} ({enforcement_role}) wants to: {interpolated}\n\n"
            "Exact action (binding):\n"
            f"```\n{shown_json}\n```\n"
            f"Tool id: {tool_name}"
        )
    return (
        "\U0001F510 Approval needed\n\n"
        f"{display} ({enforcement_role}) wants to run {short} with EXACTLY "
        "these arguments:\n\n"
        f"```\n{shown_json}\n```\n"
        f"Tool id: {tool_name}"
    )


def _card_subject(action: str) -> str:
    """What a settled card's line calls the request: the card's own action
    when the model wrote the card, else a neutral "this request" (never the
    tool's name)."""
    return f"the request to {action}" if action else "this request"


def _challenge_retired_text(
    action: str, kind: str | None, reason: str | None,
) -> str:
    """#933 — a challenge withdrawn by `cancel_matching`, by `/new` or by a
    shutdown is not a challenge that timed out, and the operator who withdrew
    it should not be told it did. *action* is the posted card's action phrase
    ("" for Casa's own fallback card)."""
    import ask_retirement

    return ask_retirement.retirement_headline(
        _card_subject(action), kind, reason,
        expired_clause="was not approved in time",
        clauses={"challenge_cancelled": "was withdrawn before you answered"},
    ) + "."


def _broker() -> Any:
    """Resolve the process broker singleton by name so a test's monkeypatch of
    ``verdict_broker.BROKER`` is honored at call time."""
    import verdict_broker

    return verdict_broker.BROKER


@dataclass
class _Challenge:
    """Coordinator-owned record for one live authorization challenge.

    The two cleanup latches (``request_settled`` — the broker future has
    resolved; ``setup_settled`` — the owned setup driver's post/settlement is
    done) gate entry removal: whichever lands SECOND removes the entry, and
    removal is identity-guarded so a stale late latch can never evict a newer
    challenge registered under the same key by a retry.
    """

    key: Any            # GrantKey | trigger_consent.TriggerConsentKey
    scope: str
    rid: str
    bot_id: int
    req: Any                       # verdict_broker.PendingRequest
    broker: Any                    # the VerdictBroker instance that owns req
    driver: "asyncio.Task | None" = None
    setup_settled: bool = False
    request_settled: bool = False
    # #1621: the card's post waits for the reply of the turn that raised the
    # call, so the hook answers without waiting for the post.
    deferred: bool = False
    # #1621/#1626: every delegation a hook marked as awaiting this approval —
    # the call that raised it and any repeat of it — for the post driver to
    # forget when the card ends without being shown.
    delegation_ids: set = field(default_factory=set)


@dataclass
class ChallengeHandle:
    """Returned synchronously by ``get_or_create``.

    ``created`` is ``False`` when an identical challenge was already pending.
    ``refused`` is ``"args_too_large"`` when the rendered challenge exceeded
    the size ceiling (no entry / no keyboard / no registration). ``settled_post``
    awaits the coordinator-owned setup driver (shielded, so a cancelled HOOK
    caller never cancels the driver — exactly ONE keyboard is ever posted) and
    then classifies the outcome.
    """

    created: bool
    refused: str | None = None
    _challenge: _Challenge | None = field(default=None, repr=False)

    async def settled_post(self) -> str:
        """``"posted"`` | ``"delivery_failed"`` | ``"inactive"`` (r2-B2/r3-B3).

        ``inactive`` = the request settled TERMINALLY (TTL timeout or /new)
        before or while the post was in flight — even a post that then
        succeeds shows an immediately-expired button, so the caller must NOT
        treat it as a live confirmation.
        """
        ch = self._challenge
        if ch is None or ch.driver is None:
            # Refused (or otherwise no live challenge) — nothing was posted.
            return "inactive"
        # Shield: a cancelled hook caller must not cancel the owned driver.
        await asyncio.shield(ch.driver)
        fut = ch.req._future
        if not fut.done():
            return "posted"
        outcome = fut.result()
        if isinstance(outcome, dict) and outcome.get("outcome") == "delivery_failed":
            return "delivery_failed"
        return "inactive"

    def answered(self) -> bool:
        """#1049: did the operator answer this challenge (either button)? An
        answer committed while the post was still settling reads back as
        ``inactive`` from :meth:`settled_post`; this tells it apart from a
        timeout or a cancellation."""
        ch = self._challenge
        if ch is None or not ch.req._future.done():
            return False
        outcome = ch.req._future.result()
        return isinstance(outcome, dict) and outcome.get("outcome") == "answered"

    @property
    def deferred(self) -> bool:
        """#1621: this challenge's card waits for the reply of the turn that
        raised it. Awaiting :meth:`settled_post` from inside that turn would
        wait for the turn itself, up to the hold's deadline."""
        ch = self._challenge
        return ch is not None and ch.deferred

    @property
    def live(self) -> bool:
        """The request has not settled: no answer, timeout or cancellation."""
        ch = self._challenge
        return ch is not None and not ch.req._future.done()

    @property
    def request_id(self) -> str:
        """The challenge's broker request id; "" when none was registered."""
        return self._challenge.rid if self._challenge is not None else ""

    def remember_delegation(self, delegation_id: str) -> None:
        """#1621/#1626: a delegation the caller marked as awaiting this
        approval. The post driver forgets every such mark when the card is
        never shown or is retired unanswered while it posts, whether or not
        the caller is still waiting for the post."""
        if self._challenge is not None and delegation_id:
            self._challenge.delegation_ids.add(delegation_id)


def _stopping(req: Any) -> bool:
    """Whether *req* was cancelled because Casa is shutting down."""
    if not req._future.done() or req._future.cancelled():
        return False
    outcome = req._future.result()
    return (isinstance(outcome, dict) and outcome.get("outcome") == "cancelled"
            and outcome.get("reason") == "casa_shutdown")


class ChallengeCoordinator:
    """Atomic challenge registration + async-settled setup driver + two-latch
    cleanup (A:§3.4).

    Release B refactor: the registration/driver/latch machinery is GENERIC
    (:meth:`register_challenge`) — what Approve *does* is supplied by the
    caller (a sync commit step + a finish-hook factory), not hardwired.
    :meth:`get_or_create` is the authz-grant flavor (GrantKey mint + agent
    continuation dispatch, byte-for-byte the pre-refactor behavior);
    ``trigger_consent.prompt_trigger_consent`` is the plugin-trigger flavor
    (consent-ack record + reconcile, no continuation).
    """

    def __init__(self) -> None:
        # Keys are hashable challenge identities: ``GrantKey`` for authz
        # grants, ``trigger_consent.TriggerConsentKey`` for trigger consents.
        self._entries: dict[Any, _Challenge] = {}
        # Strong refs to the owned setup drivers so they are never GC'd
        # mid-flight; ``drain`` awaits exactly this set at shutdown.
        self._drivers: set[asyncio.Task] = set()
        # #1049: delegated decisions waiting for their specialist's slot, and
        # the slot waits inside them — ``drain`` cuts the waits short (the
        # decision is then delivered at once, as before the wait existed) and
        # awaits the deliveries before the channels stop.
        self._continuations: set[asyncio.Task] = set()
        self._slot_waits: set[asyncio.Task] = set()
        self._stopping = False

    # -- generic registration (SYNCHRONOUS, loop-confined, single owner) -----

    def register_challenge(
        self, key: Any, *, bot_id: int, chat_id: int, operator_id: int,
        channel: Any,
        challenge_text: str, options: "list[str] | None" = None,
        on_commit_sync: "Callable[[int, dict], None] | None" = None,
        finish_factory: "Callable[[int, Any], Callable[[dict], Any]] | None" = None,
        kind: str = "authz", meta_extra: "dict | None" = None,
        timeout_s: "float | None" = None,
        card_request: "approval_card.CardRequest | None" = None,
        danger: "Collection[int]" = (),
        defer_until_reply: bool = False,
    ) -> ChallengeHandle:
        """Register ONE operator challenge keyboard for *key* (dedup by key).

        *on_commit_sync(option_index, meta)* runs in the Telegram callback
        IMMEDIATELY after a successful commit (no await between) — the
        caller's atomic record step (GrantKey mint / consent-ack write); it
        mutates the broker-owned *meta* to signal the finish hook.
        *finish_factory(message_id, req)* returns the settlement hook — the
        single serialized owner of ALL post-commit async work.

        Size validation runs BEFORE any insert: oversized ⇒ refused handle,
        NO entry, NO keyboard, NO registration. The broker scope stays
        ``authz:<bot>:<chat>`` for every kind — the Telegram DM callback
        resolves taps under that scope and fail-closes on the meta's
        bot/chat/operator. *channel* is the endpoint of bot *bot_id*: the
        keyboard is posted, and later edited, through that bot only.

        With a *card_request*, the keyboard carries the approval card written
        for it (a model's, or the request's own fallback) with Casa's bold
        entities instead of *challenge_text*. The card is written inside the
        post driver, after registration, and is never posted once the request
        has settled. The size check still applies to *challenge_text*.

        *danger* names the positions in *options* whose button is shown red:
        a choice that deletes something for good.

        *defer_until_reply* (#1621) is the protected tool call's own: its card
        is posted once the reply of the turn that raised the call has been
        sent, so the words the model wrote before the call are above the
        card. It takes effect only when the challenge has a card, the scope
        it resolves is that of a turn whose reply is not out yet
        (``TurnScope.reply_out``), and that reply goes to the chat the card is
        posted in (``TurnScope.reply_chat``); the handle then says
        ``deferred``, and a caller inside that turn answers without awaiting
        ``settled_post``, which would wait for the turn's own reply. The wait
        ends ``CARD_HOLD_S`` after registration at the latest. Every other
        caller leaves it False: its tool awaits the post inside the turn, and
        that post is the call it always was.
        """
        existing = self._entries.get(key)
        if existing is not None:
            return ChallengeHandle(created=False, _challenge=existing)

        # #328: measured in UTF-16 units — Telegram's unit. A code-point
        # ``len()`` under-counts astral characters, letting a challenge pass
        # here and then fail ``post_dm_keyboard``, which unregisters it as a
        # delivery failure — permanently denying that exact-argument action.
        if utf16_len(challenge_text) > _CHALLENGE_MAX_CHARS:
            return ChallengeHandle(created=True, refused="args_too_large")

        options = list(options or ["Approve", "Deny"])
        broker = _broker()
        rid = uuid.uuid4().hex
        lane = scope("authz", bot_id, chat_id)
        # register() shallow-copies this dict; the complete meta (minus the
        # self-referential on_commit_sync) is supplied up front.
        meta = {
            "kind": kind,
            "bot_id": bot_id,
            "chat_id": chat_id,
            "operator_id": operator_id,
            "options": options,
            "_scope": lane,
        }
        meta.update(meta_extra or {})
        # #573/#680: the operator's attention lane spans two scopes, and a live
        # SCHEDULED question in `dm:<bot>:<chat>` yields to this human-facing
        # challenge — but NOT from here. Displacement happens in `_drive`, once
        # the keyboard is actually on screen; see the note there for why.
        req, _created = broker.register(
            namespace="resident_ask", scope=lane, request_id=rid,
            timeout_s=(_CHALLENGE_TTL_S if timeout_s is None else timeout_s),
            detached=True, supersede=False, meta=meta,
        )

        # The sync step MUST mutate the BROKER-OWNED req.meta (register()
        # shallow-copied our dict), so it is attached AFTER register with the
        # broker's own dict captured — mutating the caller's original would be
        # invisible to the finish hook (which reads e.g. req.meta["minted"]).
        if on_commit_sync is not None:
            def _step(idx: int, _meta: dict = req.meta,
                      _cb: Callable[[int, dict], None] = on_commit_sync) -> None:
                _cb(idx, _meta)

            req.meta["on_commit_sync"] = _step

        ch = _Challenge(key=key, scope=lane, rid=rid, bot_id=bot_id, req=req,
                        broker=broker)
        # Request latch: fires on EVERY terminal resolution of the future
        # (answered / no_answer / cancelled / delivery_failed).
        req._future.add_done_callback(
            lambda _f, _c=ch: self._settle_request(_c)
        )
        self._entries[key] = ch

        # #1038: the challenge interpolates the model's own tool arguments, so
        # its body is model text — admitted under the scope of the turn that
        # raised it. Resolved HERE, before the poster is spawned, so the poster
        # never looks it up under a context it may not share. A challenge with
        # neither bound is Casa's own status text.
        from output_boundary import IntentKind, casa_text, resolve_scope
        _scope = resolve_scope()

        # #1621: the event this card's post waits on, or None for a card that
        # is posted as soon as it is written. A child run's scope
        # carries no event, and a turn answering in another chat does not match,
        # so their cards are never held. One deadline, set here: whatever the
        # card takes to write counts against it.
        reply_out = (
            _scope.reply_out
            if (defer_until_reply and card_request is not None
                and _scope is not None
                and _scope.reply_out is not None
                and not _scope.reply_out.is_set()
                and _scope.reply_chat == (bot_id, chat_id))
            else None)
        hold_until = 0.0
        if reply_out is not None:
            hold_until = asyncio.get_running_loop().time() + CARD_HOLD_S
            ch.deferred = True

        # Only a card with a red button names one: every other card's post is
        # the call it always was.
        red = {"danger": tuple(danger)} if danger else {}

        async def _post() -> Any:
            if card_request is not None:
                return await _post_card(card_request)
            _body = (_scope.admit(IntentKind.KEYBOARD, challenge_text)
                     if _scope is not None else casa_text(challenge_text))
            mid = await channel.post_dm_keyboard(
                chat_id=chat_id, request_id=rid, text=_body,
                options=options, **red,
            )
            # #1079: the admission recorded this body as committed to the
            # operator; only the broker's own "posted" test confirms it.
            if isinstance(mid, int):
                _body.mark_delivered()
            return mid

        async def _post_card(card_req: Any) -> Any:
            import approval_card

            card = await approval_card.write_card(card_req)
            display, entities = approval_card.render_card(card)
            # The card's status lines after a tap or a retirement reuse its
            # action; recorded on the broker-owned meta, which the finish hook
            # reads, before anything is posted.
            req.meta["card_action"] = card.action
            # #1621: a held card now waits for the turn's reply, for whatever
            # is left of the hold (nothing, when the card took that long to
            # write). At the deadline it is posted anyway. A request that
            # settles meanwhile (a /new, a timeout, Casa stopping) ends the
            # wait at once: there is no card left to hold. The request's
            # future is only watched here, never cancelled.
            if reply_out is not None:
                left = hold_until - asyncio.get_running_loop().time()
                if left > 0 and not req._future.done():
                    waiter = asyncio.ensure_future(reply_out.wait())
                    try:
                        done, _ = await asyncio.wait(
                            {waiter, req._future}, timeout=left,
                            return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        waiter.cancel()
                    if not done:
                        logger.info(
                            "approval card: the turn's reply was not out "
                            "%.0f s after the call; posting the card "
                            "(chat_id=%s)", CARD_HOLD_S, chat_id)
            # A tap, a timeout or a cancellation may have settled the request
            # while the card was being written or held. Nothing is admitted or
            # posted for it then: admission opens a send record that only a
            # delivered post may close. The non-int return is the broker's
            # nothing-was-posted signal, and unregistering a settled request
            # changes nothing. From this check to the start of the send there
            # is no await; a settlement that lands during the send itself is
            # handled as for any keyboard, by the finish hook installed on the
            # returned message id.
            if req._future.done():
                return None
            _body = (_scope.admit(IntentKind.KEYBOARD, display)
                     if _scope is not None else casa_text(display))
            # Admission only ever prepends lines; the entities move right by
            # exactly that prefix (measured in UTF-16 units by shift_entities).
            assert _body.endswith(display)
            prefix = _body[:len(_body) - len(display)]
            # Lines Casa looked up (the card's lead) are sent only while the
            # whole text, admission lines included, fits one Telegram message:
            # the ones that do not fit are dropped whole, and the card and its
            # entities are rendered again without them. It is the same
            # admission over the shorter text; nothing here awaits.
            fitted = approval_card.fit_lead(
                card, limit=approval_card.TELEGRAM_TEXT_MAX,
                prefix_units=utf16_len(prefix))
            if fitted is not card:
                display, entities = approval_card.render_card(fitted)
                _body = _body.with_text(prefix + display)
            mid = await channel.post_dm_keyboard(
                chat_id=chat_id, request_id=rid, text=_body,
                options=options, **red,
                entities=approval_card.shift_entities(entities, prefix),
            )
            if isinstance(mid, int):
                _body.mark_delivered()
            return mid

        def _finish_factory(message_id: int, _req: Any = req) -> Callable[[dict], Any]:
            if finish_factory is None:
                async def _noop(_outcome: dict) -> None:
                    return None
                return _noop
            return finish_factory(message_id, _req)

        # Spawn the owned SETUP DRIVER (strong-ref'd): it does ONLY the
        # posting / setup settlement (single registration owner — register
        # already happened synchronously above).
        driver = asyncio.get_running_loop().create_task(
            self._drive(ch, _post, _finish_factory, chat_id=chat_id,
                        channel=channel)
        )
        ch.driver = driver
        self._drivers.add(driver)
        driver.add_done_callback(self._drivers.discard)
        # #1626: however the driver ends, a delegation marked as awaiting a
        # card that was not shown, or was retired unanswered while it posted,
        # waits on nothing. Forgotten here, on the owned driver, because the
        # hook that set the mark may have been cancelled while it waited for
        # this post. A card that stands, or an answer, keeps the mark.
        driver.add_done_callback(
            lambda _t, _c=ch: self._forget_if_not_shown(_c))

        return ChallengeHandle(created=True, _challenge=ch)

    # -- the authz-grant flavor ----------------------------------------------

    def get_or_create(
        self, key: GrantKey, *, chat_id: int, operator_id: int,
        target_role: str, tool_name: str, canonical_json: str,
        enforcement_role: str, channel: Any, grants: "GrantStore",
        summary: "str | None" = None, display_name: "str | None" = None,
        plugin: str = "", declared_tool: str = "", server: str = "",
        exact: bool = True,
    ) -> ChallengeHandle:
        existing = self._entries.get(key)
        if existing is not None:
            return ChallengeHandle(created=False, _challenge=existing)

        # Rendering + size validation runs BEFORE any insert [A:§3.4]:
        # oversized -> refused handle, NO entry, NO keyboard, NO registration.
        # This rendering is the size measure only: what the operator reads is
        # the approval card below. The plugin-declared *summary* + the current
        # *display_name* are captured here into the card AND, below, the
        # settlement finish hook.
        challenge_text = render_challenge_message(
            tool_name=tool_name, enforcement_role=enforcement_role,
            canonical_json=canonical_json, summary=summary,
            display_name=display_name,
        )
        card_request = self._tool_card_request(
            key, tool_name=tool_name, canonical_json=canonical_json,
            enforcement_role=enforcement_role, summary=summary,
            display_name=display_name, plugin=plugin, declared_tool=declared_tool,
            server=server, exact=exact,
        )

        def _on_commit_sync(idx: int, meta: dict, _key: GrantKey = key) -> None:
            # Runs in the Telegram callback IMMEDIATELY after a successful
            # commit (no await between): idx 0 -> mint + record; idx 1 -> no-op.
            # #311: mint into the CALLER'S store (deps.grants in production —
            # the same store the enforcement hook consumes from), never the
            # module-global GRANTS, or an injected store never sees the
            # approval and the continuation re-challenges.
            if idx == 0:
                grants.mint(_key)
                meta["minted"] = True

        def _finish_factory(message_id: int, req: Any) -> Callable[[dict], Any]:
            # rid comes from the req itself (never an entry lookup — a retry
            # re-registered under the same key must not lend its rid here).
            return self._make_finish_hook(
                channel=channel, chat_id=chat_id, operator_id=operator_id,
                target_role=target_role, enforcement_role=enforcement_role,
                tool_name=tool_name, canonical_json=canonical_json,
                rid=req.request_id, message_id=message_id, req=req,
                display_name=display_name,
            )

        return self.register_challenge(
            key, bot_id=key.bot_id, chat_id=chat_id, operator_id=operator_id,
            channel=channel, challenge_text=challenge_text,
            on_commit_sync=_on_commit_sync, finish_factory=_finish_factory,
            kind="authz",
            meta_extra={
                "target_role": target_role,
                "grant_key": key,
                "canonical_args_json": canonical_json,
                "enforcement_role": enforcement_role,
            },
            card_request=card_request,
            # #1621: this card alone is posted after the turn's reply; the
            # hook below does not wait for its post.
            defer_until_reply=True,
        )

    @staticmethod
    def _tool_card_request(
        key: GrantKey, *, tool_name: str, canonical_json: str,
        enforcement_role: str, summary: "str | None",
        display_name: "str | None", plugin: str, declared_tool: str,
        server: str = "", exact: bool = True,
    ) -> "approval_card.CardRequest":
        """The approval card asked for a protected tool call: the facts the
        model writes it from, and the card Casa writes itself from the
        arguments when the model does not answer in time. Display only — the
        grant stays bound to *key* (the canonical arguments' hash).

        The tool is named as the plugin declares it (*declared_tool*), which
        is also the name its description was listed under; the full tool id
        carries a sanitized form of it. When the plugin serves that name from
        more than one of its servers, *server* names the one this call runs
        on, so the cards of two different tools never read alike.

        When the declared spelling does not map one to one to the runtime id
        (*exact* false: ``plugin_grants.protected_map``), the tool that runs
        may be another one: the card names the call by its runtime id, and
        carries neither the plugin's summary nor what was listed under the
        declared spelling.

        #1791: when the arguments cannot be checked against the tool's listed
        schema, the card carries Casa's own line saying so (``note``). The
        hook has already refused any undeclared name it could see.

        A plugin that declares a describe tool is asked, while the card is
        written, what this call acts on (``card_lookup``); its answer leads
        the card. It is asked with the tool's declared name and the canonical
        arguments, so only when that name is the one that runs (*exact*): a
        call named by its runtime id gets no lookup, since the plugin would
        be describing a tool that may not be the one called. Nor does a call
        of a plugin with more than one server (*server* is named only then):
        the describe tool is not told which server the call is for. The request is
        built once per registered challenge, so a repeated call that joins a
        standing card starts no second lookup."""
        import approval_card
        import card_lookup
        import tool_descriptions

        who = _resolve_display_name(display_name, enforcement_role)
        short = declared_tool or short_tool_name(tool_name)
        args = json.loads(canonical_json)
        if not exact:
            short, summary, server = tool_name, None, ""
        described = tool_descriptions.get(key.artifact_id, short) if exact else {}
        if described is None:
            logger.info(
                "approval card: no tool description cached for %s (artifact %s)",
                tool_name, key.artifact_id)
            described = {}
        facts = {
            "requested_by": who,
            "plugin": plugin,
            "tool": short,
            "tool_description": described.get("description"),
            "input_schema": described.get("inputSchema"),
            "what_the_plugin_says_it_does": summary,
            "arguments": args,
        }
        label = plugin
        if server:
            facts["server"] = server
            label = f"{plugin}, {escape_unsafe_text(server)} server"
        if not exact:
            label, short_shown = tool_name, ""   # the runtime id, never cut
        else:
            short_shown = short
        return approval_card.CardRequest(
            kind="authz", who=who,
            facts=facts,
            fallback=approval_card.tool_fallback(
                who=who, plugin=label, args=args, tool=short_shown,
                summary=_fallback_summary(summary, canonical_json,
                                          described.get("description")),
                order=_schema_order(described.get("inputSchema"))),
            note=("" if _undeclared_args(args, described.get("inputSchema")) == []
                  else UNCHECKED_NOTE),
            lookup=(card_lookup.for_call(key.artifact_id, short, args)
                    if exact and not server else None),
        )

    # -- owned setup driver -------------------------------------------------

    async def _drive(
        self, ch: _Challenge,
        post_factory: Callable[[], Any],
        finish_factory: Callable[[int], Callable[[dict], Any]],
        *, chat_id: int, channel: Any = None,
    ) -> None:
        req = ch.req
        await ch.broker.ensure_posted(req, post_factory, finish_factory)
        # #680: the operator's live SCHEDULED question is retired HERE, at
        # DELIVERY, never at admission. Retiring one is IRREVERSIBLE — its
        # single-owner finish hook edits the keyboard to expired and dispatches
        # the terminal continuation to the session that asked (INV-JOB-007) —
        # so a challenge that displaced it at admission and then failed to post
        # left the operator with NEITHER question. Displacing only once the
        # replacement is on screen makes that state unreachable rather than
        # rarer; there is nothing to compensate, because there is nothing lost.
        #
        # The predicate is exactly the one the human-`ask_user` half already
        # ships (`tools.py`, #648): membership of THIS rid in the broker's live
        # map. It is strictly stronger than "a message_id was recorded" —
        # `_run_setup` unregisters on a raise or a non-int, and `_finish` pops
        # the entry on any terminal outcome, so a live exact rid proves the post
        # delivered AND that a tap, timeout or /new did not settle it while the
        # post was in flight. Scope truthiness would NOT do: a sibling challenge
        # in the same `authz:<bot>:<chat>` scope would answer for this one.
        #
        # NO AWAIT between the check and the displacement — the pair must stay
        # atomic against the Telegram callback handler, exactly as the admission
        # -time call was. Do not insert one.
        #
        # An operator's own `ask_user` carries no `scheduled` marker and is left
        # exactly as it was; the marker-free helper is deliberate (see its
        # docstring) — a boot-window displacement has nothing to settle.
        if ch.rid in ch.broker.pending(
            namespace="resident_ask", scope=ch.scope,
        ):
            try:
                import scheduled_asks

                scheduled_asks.displace_scheduled_for_chat(
                    ch.bot_id, chat_id, "operator_challenge")
            except Exception:  # noqa: BLE001 — never fail a DELIVERED challenge
                logger.warning(
                    "authz challenge: scheduled-ask displacement failed for "
                    "chat_id=%s", chat_id, exc_info=True,
                )
        if req._setup_task is None:
            # The request was ALREADY terminal before any post — ensure_posted
            # no-ops on a done future, so no setup task exists. Settle the
            # setup latch DIRECTLY (r4-B2).
            self._settle_setup(ch)
        else:
            # The setup task exists only now (r1-B1); attach the setup latch to
            # it (already done — ensure_posted awaited it — so the callback
            # fires on the next loop turn).
            req._setup_task.add_done_callback(
                lambda _t, _c=ch: self._settle_setup(_c)
            )
        # #1621: a held card that was never shown. Its send failed, or the
        # request had settled before the send (a /new, a timeout) and nothing
        # was posted. The hook has already answered, as for a posted card, so
        # this is the one place left to say so. A card that was posted and
        # then retired says it itself, and an answered request is no failure.
        # When Casa is stopping there is nobody to tell and no time to wait
        # for a send: the mark is forgotten and nothing is posted.
        if (ch.deferred and req.meta.get("message_id") is None
                and not ChallengeHandle(created=False, _challenge=ch).answered()):
            await self._card_not_shown(
                ch, channel, chat_id, tell=not _stopping(req))

    @staticmethod
    def _forget_delegations(ch: _Challenge) -> None:
        for delegation_id in ch.delegation_ids:
            forget_delegation_awaiting_approval(delegation_id, ch.rid)
        ch.delegation_ids.clear()

    @classmethod
    def _forget_if_not_shown(cls, ch: _Challenge) -> None:
        fut = ch.req._future
        if ch.delegation_ids and fut.done() and (
                fut.cancelled()
                or not ChallengeHandle(created=False, _challenge=ch).answered()):
            cls._forget_delegations(ch)

    async def _card_not_shown(
        self, ch: _Challenge, channel: Any, chat_id: int, *, tell: bool = True,
    ) -> None:
        """#1621: forget the delegation the hook marked as awaiting this
        approval, as the hook does when it sees a post fail, and tell the
        operator once, in the card's chat, with Casa's own line. Best effort:
        a notice that cannot be sent is logged, and nothing more is tried."""
        self._forget_delegations(ch)
        if not tell:
            return
        told = False
        try:
            notice = getattr(channel, "deliver_casa_notice", None)
            if notice is not None:
                told = await notice(chat_id, _CARD_NOT_SHOWN) is True
        except Exception:  # noqa: BLE001 — a driver task: log, never raise
            logger.warning("approval card: the not-shown notice raised",
                           exc_info=True)
        if not told:
            logger.warning(
                "approval card not shown, and the operator could not be told "
                "(chat_id=%s)", chat_id)

    # -- the single-owner authz finish hook ---------------------------------

    def _make_finish_hook(
        self, *, channel: Any, chat_id: int, operator_id: int,
        target_role: str, enforcement_role: str, tool_name: str,
        canonical_json: str, rid: str, message_id: int, req: Any,
        display_name: "str | None" = None,
    ) -> Callable[[dict], Any]:
        # Same render-time guard as the challenge headline (W2): the approved
        # and denied settlements name the agent; withdrawn/expired do not.
        display = _resolve_display_name(display_name, enforcement_role)

        def _action() -> str:
            # The posted card's action, recorded on the request before the
            # post; "" when Casa posted its own fallback card.
            action = req.meta.get("card_action")
            return action if isinstance(action, str) else ""

        def _reached() -> str:
            # Who a failed continuation did not reach, by name: the agent
            # that raised the call, or for a delegated call the resident that
            # delegated it (the continuation goes back to that resident).
            if target_role == enforcement_role:
                return display
            try:
                import tools as tools_mod
                name = tools_mod._display_name_for_role(target_role)
            except Exception:  # noqa: BLE001 — a name only; fall back to the role
                name = None
            return _resolve_display_name(name, target_role)

        # A challenge continues to *target_role*: the resident that delegated,
        # or the agent whose own chat the call was raised in.
        async def _dispatch_continuation(text: str) -> bool:
            return await channel._dispatch_button_continuation(
                chat_id=chat_id, user_id=operator_id,
                target_role=target_role, request_id=rid, text=text,
            )

        async def _safe_dispatch(text: str) -> bool:
            """A dispatch that raises never leaves the finish hook: the
            operator would be left holding the ✅ approval edit for a
            continuation that was never spawned, with only a broker log to
            show for it. Nothing was spawned, the grant is already minted and
            a retry is idempotent, so "say 'retry' in chat" is exactly right.
            ``CancelledError`` stays control flow.
            """
            try:
                return await _dispatch_continuation(text)
            except Exception:  # noqa: BLE001 — never raise into the tap hook
                logger.exception(
                    "authz continuation dispatch failed (%s)", target_role)
                return False

        async def _deliver(text: str, fail_text: str) -> None:
            if not await _safe_dispatch(text):
                await channel.edit_dm_message(chat_id, message_id, fail_text, literal=True)

        async def _hand_over(text: str, fail_text: str) -> None:
            """#1049: a delegated call's decision goes back to the resident that
            delegated, which must delegate again — and a sync delegation
            degraded to `pending` keeps its specialist's slot until the run
            ends, so a continuation dispatched at once is refused `busy`. It is
            handed over once the slot is free (bounded under the grant's TTL;
            on timeout, as before), on a task of its own: this hook is awaited
            by the broker's global hook drain, which shutdown waits on.
            Everything else is delivered inline."""
            if enforcement_role == target_role or self._stopping:
                await _deliver(text, fail_text)
                return
            self._spawn_continuation(self._after_slot(
                chat_id, enforcement_role, lambda: _deliver(text, fail_text)))

        async def _tell_expired() -> None:
            """#1802: nobody answered in time. The agent the decision would
            have gone to reads so in its own conversation, in a line of Casa's
            (``_EXPIRED_LINE``), and tells the operator itself. One attempt,
            not waited for beyond the bus taking the line; a line that is not
            written is logged, and the card already says the request expired."""
            if self._stopping:
                return
            try:
                import agent as agent_mod
                why = await agent_mod.write_line(
                    target_role,
                    _EXPIRED_LINE.format(role=enforcement_role, tool=tool_name,
                                         args=canonical_json),
                    what="approval expired")
            except Exception:  # noqa: BLE001 — never raise into the broker's hook
                logger.warning("approval expired: the line for %s raised",
                               target_role, exc_info=True)
                return
            if why is not None:
                logger.info("approval expired: %s was not told (%s)",
                            target_role, why)

        async def _finish(outcome: dict) -> None:
            o = outcome.get("outcome") if isinstance(outcome, dict) else None
            if o != "answered":
                await channel.edit_dm_message(
                    chat_id, message_id,
                    _challenge_retired_text(
                        _action(), o, outcome.get("reason")
                        if isinstance(outcome, dict) else None),
                    literal=True,
                )
                if o == "no_answer":
                    await _tell_expired()
                return
            action = _action()
            idx = outcome.get("option_index")
            if idx == 0:
                if not req.meta.get("minted"):
                    # Commit landed but the sync step never recorded the mint
                    # (raised + swallowed) — surface the internal error and
                    # NEVER dispatch an authorization the store can't back.
                    await channel.edit_dm_message(
                        chat_id, message_id,
                        "internal error recording the approval — "
                        "call the tool again",
                        literal=True,
                    )
                    return
                # Edit the SUCCESS state FIRST, then dispatch, then overwrite
                # ONLY on dispatch failure (ordered inside this one hook task).
                await channel.edit_dm_message(
                    chat_id, message_id,
                    f"✅ Approved — {display} can {action}, once, in the next "
                    f"{_GRANT_TTL_MINUTES} minutes."
                    if action else
                    f"✅ Approved — {display} can go ahead with this request "
                    f"once, in the next {_GRANT_TTL_MINUTES} minutes.",
                    literal=True,
                )
                await _hand_over(
                    "[authorization approved]: have "
                    f"{enforcement_role} call {tool_name} with EXACTLY "
                    f"these arguments:\n{canonical_json}",
                    # The grant serves an identical retry, said in this chat
                    # (the one the card is in).
                    f"⚠️ Approved, but {_reached()} couldn't be reached to do "
                    'it — say "retry" in this chat.',
                )
            else:
                await channel.edit_dm_message(
                    chat_id, message_id,
                    f"❌ Denied — {display} won't {action}."
                    if action else
                    f"❌ Denied — {display} won't go ahead with this request.",
                    literal=True,
                )
                # #1071: bound to the one call refused, as the approval is —
                # a tool-wide "do not retry {tool}" read as a ban on the tool
                # and the operator's later requests for it were refused.
                await _hand_over(
                    "[authorization denied]: the operator refused "
                    f"{enforcement_role} calling {tool_name} with these "
                    f"arguments:\n{canonical_json}\nThis refuses that one "
                    "call. Do not make it again on your own. A later request "
                    f"from the operator for {tool_name} is a new request: make "
                    "or delegate the call and follow Casa's authorization "
                    "result.",
                    # The denial stands; only the agent's notice of it
                    # failed, so nothing runs either way.
                    f"⚠️ Denied — {_reached()} couldn't be told; nothing will "
                    "run.",
                )

        return _finish

    # -- #1049: delegated decisions delivered once the specialist is free ----

    def _spawn_continuation(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._continuations.add(task)
        task.add_done_callback(self._continuations.discard)

    async def _after_slot(
        self, chat_id: int, role: str, deliver: Callable[[], Any],
    ) -> None:
        # Checked here, not only in the finish hook: a task queued before the
        # shutdown drain swept the waits but started after it would begin a
        # wait nobody cancels.
        if not self._stopping:
            await self._wait_for_slot(chat_id, role)
        try:
            await deliver()
        except Exception:  # noqa: BLE001 — a background task: log, never raise
            logger.exception("authz continuation delivery failed for %s", role)

    async def _wait_for_slot(self, chat_id: int, role: str) -> None:
        import tools as tools_mod

        wait = asyncio.ensure_future(tools_mod.wait_for_delegation_slot(
            chat_id, role, _APPROVAL_SLOT_WAIT_S))
        self._slot_waits.add(wait)
        try:
            await asyncio.wait({wait})
        finally:
            self._slot_waits.discard(wait)
            if not wait.done():
                wait.cancel()
        if not wait.cancelled() and wait.exception() is not None:
            logger.warning("authz continuation: slot wait failed for %s",
                           role, exc_info=wait.exception())

    # -- two-latch cleanup (coordinator-driven, never inside the edit) ------

    def _settle_request(self, ch: _Challenge) -> None:
        ch.request_settled = True
        self._maybe_remove(ch)

    def _settle_setup(self, ch: _Challenge) -> None:
        ch.setup_settled = True
        self._maybe_remove(ch)

    def _maybe_remove(self, ch: _Challenge) -> None:
        if not (ch.setup_settled and ch.request_settled):
            return
        # Identity-guarded: only evict THIS challenge, never a newer one that a
        # retry may have registered under the same key.
        if self._entries.get(ch.key) is ch:
            del self._entries[ch.key]

    # -- read-only liveness (#1164) -------------------------------------------

    def live_kinds(self, *, chat_id: int, operator_id: int) -> list[str]:
        """The distinct kinds (sorted) of the challenges still open for this
        operator's DM — a request that has not settled, whether its keyboard
        is on screen or still being posted. Liveness reads the REQUEST, never
        ``_entries`` membership: an entry outlives its request until the
        second latch lands. Only the kind is returned — no key, subject,
        arguments, requester or count — and nothing is touched."""
        kinds = set()
        for ch in list(self._entries.values()):
            meta = ch.req.meta
            if (not ch.req._future.done()
                    and meta.get("chat_id") == chat_id
                    and meta.get("operator_id") == operator_id):
                kinds.add(str(meta.get("kind")))
        return sorted(kinds)

    # -- cancellation / drain ----------------------------------------------

    def cancel_matching(
        self, *, role: str | None = None, artifact: str | None = None,
        chat: int | None = None, plugin: str | None = None,
        persona: str | None = None,
        reason: str = "challenge_cancelled",
    ) -> int:
        """Cancel the broker records for every live challenge matching ANY of
        the provided filters (keyboard -> retired via the finish hook, worded
        by *reason*). Returns the number of records actually cancelled."""

        def _matches(k: Any) -> bool:
            # getattr-based so BOTH key types match on the fields they carry:
            # GrantKey has all three; TriggerConsentKey carries artifact_id
            # only (a lifecycle artifact invalidation must kill its pending
            # consent keyboard; role/chat filters never match it).
            if role is not None and getattr(k, "enforcement_role", None) == role:
                return True
            if artifact is not None and getattr(k, "artifact_id", None) == artifact:
                return True
            if chat is not None and getattr(k, "chat_id", None) == chat:
                return True
            # plugin filter (Terra shipB-r1 P1-1): trigger_ack_revoke kills a
            # plugin's PENDING consent keyboards so a stale Approve tap can
            # never undo the revoke. GrantKey has no `plugin` attr ⇒ never
            # matched by this filter.
            if plugin is not None and getattr(k, "plugin", None) == plugin:
                return True
            # persona filter (#543): persona_remove / persona_ack_revoke kill a
            # persona's PENDING install keyboards, matching
            # PersonaInstallConsentKey.persona_id. This is best-effort only —
            # an ALREADY-ANSWERED challenge cannot be cancelled, which is why
            # the authoritative guard is the ack ledger's revocation
            # generation, not this sweep.
            if persona is not None and getattr(k, "persona_id", None) == persona:
                return True
            return False

        matched = [ch for k, ch in self._entries.items() if _matches(k)]
        n = 0
        for ch in matched:
            if ch.broker.cancel(
                namespace="resident_ask", scope=ch.scope,
                request_id=ch.rid, reason=reason,
            ):
                n += 1
        return n

    async def drain(self) -> None:
        """Await all outstanding setup-driver tasks (r4-B2/r5-B2). Called from
        casa_core's shutdown ladder AFTER ``BROKER.cancel_all()`` so a draining
        driver can only find a cancelled request (no fresh keyboard is posted).

        #1049: also cuts every delegated decision's slot wait short, so the
        decision is delivered now rather than holding shutdown for up to
        ``_APPROVAL_SLOT_WAIT_S``, and awaits those deliveries."""
        self._stopping = True
        for wait in list(self._slot_waits):
            wait.cancel()
        pending = list(self._drivers) + list(self._continuations)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


# Process-wide singleton (mirrors GRANTS): casa_core's shutdown ladder and the
# resident authz hook (Task 7) import THIS instance.
CHALLENGES = ChallengeCoordinator()


# ---------------------------------------------------------------------------
# make_resident_authz_hook + AuthzDeps (A:§3.2) — Part 3 (Task 7)
# ---------------------------------------------------------------------------
#
# The enforcement core: a fail-closed PreToolUse hook the SDK invokes for EVERY
# tool call. It passes through unprotected tools untouched, and for a PROTECTED
# plugin tool it gates on turn provenance, consumes a single-use grant if one
# exists, and otherwise posts (or reuses) an operator confirmation challenge and
# DENIES the call — telling the model to retry the identical call after the
# operator taps Approve.
#
# The approval token is server-side only (``GrantStore``); it never enters model
# context. Every degraded path (wrong provenance, restart, expiry, oversized /
# unserializable args, unconfirmed teardown, ANY internal exception) fails
# CLOSED to an explicit SDK ``deny`` — an ESCAPED callback exception would
# become an SDK error control response, not a deny, which would violate the
# §3.1 fail-closed contract, so the entire protected path runs inside a
# try/except that re-raises only ``CancelledError``.


@dataclass
class AuthzDeps:
    """Runtime deps the hook resolves LAZILY at call time (r1-B7).

    ``channel`` is the Telegram transport. The confirmation button is posted
    through the endpoint of the grant identity's bot (``channel.endpoint``),
    in that bot's chat with the operator. ``grants`` / ``challenges`` are the
    process-wide ``GRANTS`` / ``CHALLENGES`` singletons in production, injected
    here so tests can substitute fakes.
    """

    channel: Any
    grants: GrantStore
    challenges: ChallengeCoordinator
    # CURRENT ``cfg.character.name`` (W2) — resolved LAZILY at call time by the
    # factory so a reload's new name surfaces on the next challenge; ``None`` /
    # empty / unsafe falls back to the role string at render time.
    display_name: "str | None" = None


# Deny reasons — one source of truth (tests assert on these exact strings).
_DENY_UNSUPPORTED_ORIGIN = (
    "protected action requires operator confirmation over the Telegram DM "
    "(unsupported origin)"
)
_DENY_ROLE_MISMATCH = "execution-role mismatch"
_DENY_UNRENDERABLE = (
    "arguments cannot be rendered for confirmation (unserializable / too "
    "large) — narrow the call"
)
_DENY_PENDING = (
    # #221: same instruction-not-description rule as _DENY_POSTED below. The
    # old wording ("waiting for the user's tap") is exactly the phrasing the
    # §Protected tools rule forbids the resident from repeating.
    "not executed: operator authorization is already outstanding for this "
    "exact call. Produce NO user-facing narration and end your turn now."
)
_DENY_DELIVERY_FAILED = "could not post the confirmation button — try again"
_DENY_INACTIVE = (
    "the confirmation expired before it could be delivered — call again"
)
_DENY_POSTED = (
    # #221: this string is the PROXIMAL cause of a doctrine violation, so it
    # is written as an instruction, not as a description. The old wording
    # ("a confirmation button was posted to the user…") described the UI, and
    # the resident paraphrased it straight back to the operator ("Sent you an
    # approval prompt — tap Approve when you're ready"), which the §Protected
    # tools rule in every resident prompt explicitly forbids: the operator
    # already sees the button, and any "waiting for you" phrasing is false the
    # moment they tap. Describing the UI to a model invites the model to
    # relay it. So: NO user-facing fact here at all — not even "the UI was
    # delivered", which is just as paraphrasable ("I sent the confirmation
    # separately"). Only the control flow the model needs.
    "not executed: awaiting operator authorization. Produce NO user-facing "
    "narration and end your turn now. When authorization arrives, retry the "
    "SAME call with EXACTLY the same arguments."
)
_DENY_INTERNAL = "internal authorization error — the call was not executed"
_DENY_NOT_OPERATOR = (
    # #368: an authorization challenge is answerable only by the configured
    # operator, so a turn from any other sender is refused OUTRIGHT — posting
    # a challenge would hand the requester their own approval button. Same
    # instruction-not-description rule as _DENY_POSTED: control flow only,
    # nothing about who is (or is not) at the keyboard for the model to relay.
    "not executed: this protected action requires authorization by the "
    "configured operator, and this conversation cannot provide it. Do NOT "
    "retry the call."
)


@dataclass(frozen=True)
class GrantIdentity:
    """Who may consume a grant for the current turn's call — ``GrantKey``
    minus the call's own ``tool_name``/``args_hash`` (#792). Derived by
    :func:`resolve_grant_identity`, the ONE derivation both the authz hook
    and the result broker use, so the two cannot drift: a capability
    reference is redeemable by exactly whoever could consume a grant for the
    same call.

    ``bot_id`` is the bot the challenge for the call is posted through, read
    from that endpoint when the identity is formed: the turn's route
    resolved to its endpoint. It is part of the identity, never a route
    value."""
    operator_id: int
    bot_id: int
    chat_id: int
    enforcement_role: str
    artifact_id: str
    # Advisory routing for the challenge continuation, never identity:
    # excluded from equality so a reference minted on one turn compares equal
    # to the identity derived on a later turn of the same operator/chat/role/
    # artifact.
    target_role: str | None = field(default=None, compare=False)
    # S3 §6: the sync delegation this delegated turn runs under (the
    # server-stamped ``_delegation_id`` the child origin carries) — the echo
    # ledger's owner key for a post made inside it. Advisory, like
    # ``target_role``: never identity, excluded from equality and binding.
    delegation_id: str = field(default="", compare=False)
    # Where the call's posts physically go — a card, a link, a file, a run
    # card, a Stop line — or ``None`` when they go nowhere. A task's call
    # carries the delivery its task was born with, ``None`` included, copied
    # and never recomputed; any other turn's posts go to its own chat.
    # Advisory, like ``target_role``: never identity.
    delivery: "TgAddress | None" = field(default=None, compare=False)

    def __post_init__(self) -> None:
        _require_bot_id(self.bot_id)


def _route_bot(route_source: dict, *, site: str) -> "tuple[int | None, str | None]":
    """The bot an identity is formed for: *route_source*'s route resolved to
    its endpoint, and that endpoint's own id. Returns ``(bot_id, None)``, or
    ``(None, reason)``: ``"channel_unavailable"`` when the endpoint has no
    id yet (its token has never completed ``getMe``), so no challenge can be
    keyed or posted; ``"unreachable"`` when there is no Telegram transport,
    no route, or a route with no endpoint."""
    from channels.tg_address import (
        EndpointNotReady, EndpointUnavailable, RouteMissing)
    from channels.telegram_transport import telegram_transport

    transport = telegram_transport()
    if transport is None:
        return None, "unreachable"
    try:
        ep = transport.endpoint_for_route(route_source, site=site)
        return ep.bot_id, None
    except EndpointNotReady:
        return None, "channel_unavailable"
    except (RouteMissing, EndpointUnavailable, AddressError) as exc:
        logger.error("authz identity: no endpoint for the route (%s): %s",
                     site, exc)
        return None, "unreachable"


def _route_agent(route_source: dict) -> str:
    """The agent role whose endpoint *route_source*'s route resolves to
    (``""`` when none): the chat a non-task turn may post in is its own
    only if this is the turn's executing role."""
    from channels.tg_address import (
        EndpointNotReady, EndpointUnavailable, RouteMissing)
    from channels.telegram_transport import telegram_transport
    transport = telegram_transport()
    if transport is None:
        return ""
    try:
        ep = transport.endpoint_for_route(route_source, site="authz_delivery")
    except (EndpointNotReady, EndpointUnavailable, RouteMissing, AddressError):
        return ""
    role = getattr(ep, "default_agent", "")
    return role if isinstance(role, str) else ""


def resolve_grant_identity(role: str, artifact_id: str = ""):
    """The authz hook's identity derivation, factored (#792).

    Returns ``(identity, reason)``: ``identity`` is a :class:`GrantIdentity`
    (with ``artifact_id`` filled from the argument) and ``reason`` is
    ``None``; or ``identity`` is ``None`` and ``reason`` is one of
    ``"unsupported_origin"``
    (not a DM/button/setup turn executed directly or by delegation, or no
    operator/chat id), ``"role_mismatch"`` (the closure's role is not the
    turn's execution role); or, for an origin carrying Casa's
    ``plugin_setup`` marker (#1015), ``"setup_target_mismatch"``
    (the Casa-stamped ``plugin_setup_target`` is not the executing role) or
    ``"setup_operator_changed"`` (the origin's ids are not the operator as
    configured NOW, or no Telegram channel is up to say who that is). Every
    branch is the hook's own, in its order; the hook maps the reason to its
    deny text.

    Last, the identity's bot is read from the endpoint the turn's route
    resolves to — never copied from the route.
    When that endpoint has no id yet the reason is ``"channel_unavailable"``:
    the challenge could not be posted, and nothing has been registered.

    The identity's ``delivery`` is a task's birth-time delivery when the
    origin carries one (``None`` included). Otherwise it is the turn's own
    chat, and only when that chat's endpoint is the executing role's own;
    a turn running another agent there gets ``None`` and posts nothing.

    First of all, a record built from a line of Casa's own in a role's main
    (``role_tree.note_message``: the record of a turn the SDK started there,
    of the time between turns, and of a worker's call) has no person behind
    it. It gets the operator as configured now, on the record's bot and
    chat, with the approval addressed back to *role* itself
    (:func:`_note_identity`), or ``"channel_unavailable"`` when that chat is
    not the operator's. Only a record that is exactly such a line takes
    this path: a line of Casa's, for *role* executing it, outside any
    delegation.
    """
    import agent as agent_mod
    from provenance import strict_positive_id, turn_provenance
    from role_tree import NOTE_MARK

    origin = agent_mod.origin_var.get(None) or {}
    if (origin.get("synthetic") == NOTE_MARK
            and origin.get("source") == "casa"
            and origin.get("execution_role") == role
            and "_delegation_id" not in origin):
        return _note_identity(origin, role, artifact_id)

    prov = turn_provenance()

    # #1015: the setup-marker gate runs FIRST, before the identity return. A
    # setup-marked origin yields an identity only on a direct or delegated
    # turn whose executing role is the stamped target and whose ids are the
    # operator's as configured at this moment.
    # #1046: a plugin-ERASE marker is gated identically, on its own target.
    from provenance import CASA_PLUGIN_TURN_TARGETS
    marker = origin.get("synthetic")
    if marker in CASA_PLUGIN_TURN_TARGETS:
        if prov.transport != "setup":
            return None, "unsupported_origin"
        if origin.get(CASA_PLUGIN_TURN_TARGETS[marker]) != role:
            return None, "setup_target_mismatch"
        live = _live_operator_identity()
        stamped = (strict_positive_id(origin.get("chat_id")),
                   strict_positive_id(origin.get("user_id")))
        if live is None or stamped != live:
            return None, "setup_operator_changed"

    if (prov.transport not in ("dm", "button", "setup", "continuation")
            or prov.execution not in ("direct", "delegated")):
        return None, "unsupported_origin"
    if role != origin.get("execution_role"):
        return None, "role_mismatch"
    operator_id = strict_positive_id(origin.get("user_id"))
    chat_id = strict_positive_id(origin.get("chat_id"))
    if operator_id is None or chat_id is None:
        return None, "unsupported_origin"
    bot_id, why = _route_bot(origin, site="authz")
    if bot_id is None:
        return None, (why if why == "channel_unavailable"
                      else "unsupported_origin")
    delegation_id = origin.get("_delegation_id")
    from provenance import task_delivery
    is_task, delivery = task_delivery(origin)
    if not is_task:
        # Not a task: the turn's posts go to its own chat, but only when that
        # chat is the executing agent's own. A turn running another agent in
        # this chat (a delegation that carries no task delivery) posts
        # nothing: an agent's surface never lands in someone else's chat.
        delivery = (TgAddress(bot_id, chat_id)
                    if _route_agent(origin) == role else None)
    return GrantIdentity(
        operator_id=operator_id, bot_id=bot_id, chat_id=chat_id,
        enforcement_role=role, artifact_id=artifact_id,
        target_role=origin.get("role"),
        delegation_id=delegation_id if isinstance(delegation_id, str) else "",
        delivery=delivery,
    ), None


def _note_identity(origin: dict, role: str, artifact_id: str):
    """:func:`resolve_grant_identity` for a record of a line of Casa's in
    *role*'s main: the operator as configured now, in the record's chat, on
    the record's bot; the approval goes back to *role* and is posted there.
    ``"channel_unavailable"`` when no operator is configured or the record's
    chat is not his."""
    from provenance import strict_positive_id

    live = _live_operator_identity()
    chat_id = strict_positive_id(origin.get("chat_id"))
    if live is None or chat_id is None or chat_id != live[0]:
        return None, "channel_unavailable"
    bot_id, why = _route_bot(origin, site="authz")
    if bot_id is None:
        return None, (why if why == "channel_unavailable" else "unsupported_origin")
    return GrantIdentity(
        operator_id=live[1], bot_id=bot_id, chat_id=chat_id,
        enforcement_role=role, artifact_id=artifact_id,
        target_role=role, delivery=TgAddress(bot_id, chat_id),
    ), None


def _live_operator_identity() -> "tuple[int, int] | None":
    """The configured operator's ``(chat_id, user_id)`` as of NOW (#1015):
    the operator the Telegram transport serves, one per deployment and the
    same on every bot. A private chat's id equals its user's id, so the pair
    is ``(operator, operator)``. ``None`` when no Telegram transport is up or
    no valid private chat is configured — the setup gate then refuses,
    fail-closed. Lazy import: the transport module reaches ``tools``."""
    from channels.telegram_transport import telegram_transport
    transport = telegram_transport()
    if transport is None:
        return None
    operator = transport.operator_user_id()
    if operator is None:
        return None
    return operator, operator


def _note_approval(tool_use_id: "str | None", kind: str, key: GrantKey) -> None:
    """#1252: tell the running turn's scope what the hook decided for this
    call — ``"pending"`` when its deny leaves an approval keyboard up,
    ``"consumed"`` when it spent the operator's grant. Written before the hook
    returns, so the record exists before the CLI writes the call's result.
    The record goes to the scope the challenge resolves. Never raises: the
    hook's answer must not depend on it."""
    try:
        from output_boundary import resolve_scope
        scope = resolve_scope()
        if scope is not None:
            scope.note_approval(tool_use_id, kind, key)
    except Exception:  # noqa: BLE001 — a record is never worth a changed answer
        logger.debug("approval record skipped (kind=%s)", kind, exc_info=True)


def make_resident_authz_hook(
    role: str,
    protected: dict[str, dict],
    deps_factory: "Callable[[], AuthzDeps | None]",
) -> "Callable":
    """Build the fail-closed PreToolUse authz hook for one resident/specialist.

    ``role`` is the agent's own (plain, tier-stripped) role — asserted equal to
    ``origin.execution_role`` as defense in depth and used as
    ``GrantKey.enforcement_role``. ``protected`` maps each full tool name to
    ``{"artifact_id", "summary", "plugin", "tool"}`` (from
    ``plugin_grants.protected_map`` over the SAME ``ResolutionResult`` used to
    build the agent's options — a mid-TTL plugin update changes the artifact
    and invalidates the grant). Only ``artifact_id`` binds: it goes into the
    GrantKey. ``summary``, ``plugin`` and the declared tool name ``tool`` are
    display-only and feed the operator's approval card.
    ``deps_factory`` resolves the Telegram channel + stores LAZILY at call time;
    ``None`` (no DM reachable) is the unsupported-origin deny.

    The returned callable matches the SDK ``HookCallback`` signature
    ``(input_data, tool_use_id, context) -> HookJSONOutput``: ``{}`` passthrough,
    or the shipped ``PreToolUseHookSpecificOutput`` deny shape (mirrors
    ``hooks._deny``).
    """
    from hooks import _deny  # mirror the shipped PreToolUse deny shape

    async def _hook(
        input_data: "dict[str, Any]",
        tool_use_id: "str | None",
        context: "dict[str, Any]",
    ) -> "dict[str, Any]":
        tool_name = (input_data or {}).get("tool_name", "")
        if tool_name not in protected:
            # Passthrough: unprotected tool — never touch the store/coordinator
            # or even resolve deps.
            return {}
        # ---- fail-closed wrapper (r4-B2): everything below returns a VALID
        # deny on any non-cancellation exception; CancelledError re-raises. ----
        try:
            import agent as agent_mod
            from provenance import strict_positive_id, turn_provenance

            prov = turn_provenance()

            tool_input = (input_data or {}).get("tool_input") or {}

            # Shared authorization tail (#368/#336/#221 discipline unchanged):
            # operator check ⇒ canonicalize ⇒ single-use grant consume ⇒ else
            # post/reuse ONE challenge and deny.
            async def _authorize(
                *, deps: "AuthzDeps", operator_id: int, bot_id: int,
                chat_id: int, target_role: "str | None",
            ) -> "dict[str, Any]":
                # The challenge is posted, edited and answered on the
                # identity's own bot: the endpoint registered under it.
                endpoint = deps.channel.endpoint(bot_id)
                # #368: only the CONFIGURED operator may satisfy a challenge —
                # deny OUTRIGHT for any other sender, BEFORE the grant lookup and
                # with NO challenge (the requester must never receive their own
                # approval button). Accept-all mode (empty telegram_chat_id) ⇒ NO
                # sender is the operator (#336). Fail-closed when the channel
                # cannot answer the question.
                is_op = getattr(endpoint, "_user_id_is_operator", None)
                if not callable(is_op) or not is_op(operator_id):
                    return _deny(_DENY_NOT_OPERATOR)

                # Canonicalize — the args_hash for the grant key AND the
                # challenge body. Unserializable ⇒ deny with NO challenge (an
                # unrenderable call can never match a grant minted from a valid
                # hash).
                try:
                    canonical_json = canonical_args_json(tool_input)
                except ValueError:
                    return _deny(_DENY_UNRENDERABLE)
                args_hash = hashlib.sha256(
                    canonical_json.encode("utf-8")).hexdigest()

                # #1791: a name the tool's listed schema does not declare, at
                # any depth, would never reach the tool, so the call is refused
                # before any grant is consumed or any card raised. A call that
                # cannot be checked goes on; its card says so. A name that does
                # not map one to one to the runtime id has no schema Casa can
                # trust to be this tool's: not checked.
                entry = protected[tool_name]
                exact = entry.get("exact", True)
                short = entry.get("tool") or short_tool_name(tool_name)
                import tool_descriptions
                described = await tool_descriptions.described(
                    entry["artifact_id"], short) if exact else None
                schema = (described or {}).get("inputSchema")
                unknown = _undeclared_args(tool_input, schema)
                if unknown:
                    return _deny(_deny_undeclared(short, unknown, schema))

                key = GrantKey(
                    operator_id=operator_id, bot_id=bot_id, chat_id=chat_id,
                    enforcement_role=role,
                    artifact_id=protected[tool_name]["artifact_id"],
                    tool_name=tool_name, args_hash=args_hash,
                )

                # Single-use consume (provenance already gated above).
                if deps.grants.consume(key):
                    _note_approval(tool_use_id, "consumed", key)
                    return {}  # allow — operator freshly approved THIS call.

                # No grant — post (or reuse) a confirmation challenge and deny.
                # get_or_create renders + size-validates BEFORE any coordinator
                # insert (too-large ⇒ refused).
                handle = deps.challenges.get_or_create(
                    key, chat_id=chat_id, operator_id=operator_id,
                    target_role=target_role, tool_name=tool_name,
                    canonical_json=canonical_json, enforcement_role=role,
                    channel=endpoint, grants=deps.grants,
                    summary=protected[tool_name].get("summary"),
                    display_name=deps.display_name,
                    plugin=protected[tool_name].get("plugin", ""),
                    declared_tool=protected[tool_name].get("tool", ""),
                    server=protected[tool_name].get("server", ""),
                    exact=exact,
                )
                if handle.refused == "args_too_large":
                    return _deny(_DENY_UNRENDERABLE)
                # #1049: noted BEFORE the post settles — an Approve that commits
                # while the post is still settling reads back as `inactive`,
                # and that approval is just as live.
                delegation_id = str(
                    (agent_mod.origin_var.get(None) or {}).get(
                        "_delegation_id") or "")
                rid = handle.request_id
                note_delegation_awaiting_approval(delegation_id, rid)
                # #1626: the challenge keeps it too, so the post driver forgets
                # it when the card ends up not shown, even if this hook is
                # cancelled while it waits for the post below.
                handle.remember_delegation(delegation_id)
                # #1621: a card that waits for this turn's reply is not
                # waited for here — the reply is sent only after this hook
                # has answered. The call is recorded as pending now, before
                # its card is posted; a card that then cannot be shown is told
                # to the operator by the post driver.
                if handle.deferred and handle.live:
                    _note_approval(tool_use_id, "pending", key)
                    return _deny(_DENY_PENDING if handle.created is False
                                 else _DENY_POSTED)
                if handle.created is False:
                    # Identical challenge already registered. Registration is
                    # not delivery: its post may still be in flight and may
                    # fail. #1252's cut is recorded only once that post has
                    # settled as posted — the same wait the POSTED path below
                    # already makes, never longer (shielded: this hook's
                    # cancellation never cancels the owner's post). The answer
                    # to the model is unchanged.
                    if await handle.settled_post() == "posted":
                        _note_approval(tool_use_id, "pending", key)
                    elif not handle.answered():
                        # No card stands and nobody answered: the delegation
                        # noted above waits on nothing, as on the paths below.
                        forget_delegation_awaiting_approval(delegation_id, rid)
                    return _deny(_DENY_PENDING)

                # settled_post awaits the coordinator-owned setup driver
                # (shielded); deny latency ≈ one Telegram post RTT.
                outcome = await handle.settled_post()
                if outcome == "delivery_failed":
                    forget_delegation_awaiting_approval(delegation_id, rid)
                    return _deny(_DENY_DELIVERY_FAILED)
                if outcome == "inactive":
                    # #1049: an expiry or a cancellation leaves no decision to
                    # wait for; an answer that raced the post does.
                    if not handle.answered():
                        forget_delegation_awaiting_approval(delegation_id, rid)
                    return _deny(_DENY_INACTIVE)
                _note_approval(tool_use_id, "pending", key)
                if (input_data or {}).get("agent_id"):
                    # A worker's card: the agent of the chat reads on its
                    # next turn that he was shown it.
                    import role_tree
                    role_tree.record_shown(bot_id, chat_id, "an approval card",
                                           short_tool_name(tool_name))
                return _deny(_DENY_POSTED)

            # 1./2./3. Identity — the ONE derivation shared with the result
            # broker (#792): the transport/execution gate
            # (provenance is consulted BEFORE any grant lookup — a copied
            # chat_id/user_id on a webhook turn can never consume a grant),
            # then the explicit role-mismatch deny (defense in depth).
            identity, why = resolve_grant_identity(role)
            if identity is None:
                if why == "channel_unavailable":
                    # The bot the challenge would go through has no id yet,
                    # so it cannot post one: the same answer as a challenge
                    # whose keyboard failed to post.
                    return _deny(_DENY_DELIVERY_FAILED)
                if why == "role_mismatch":
                    return _deny(_DENY_ROLE_MISMATCH)
                # unsupported_origin and the #1015 setup reasons
                # (setup_target_mismatch / setup_operator_changed) share the
                # unsupported-origin text.
                return _deny(_DENY_UNSUPPORTED_ORIGIN)

            # 4. Resolve the DM channel + stores lazily. None ⇒ no DM reachable
            # (the unsupported-origin deny).
            deps = deps_factory()
            if deps is None:
                return _deny(_DENY_UNSUPPORTED_ORIGIN)

            # target_role is the ORIGINATING resident (for a delegated
            # specialist this is origin.role, i.e. the assistant — the
            # continuation routes back to her; B1 ruling).
            return await _authorize(
                deps=deps, operator_id=identity.operator_id,
                bot_id=identity.bot_id, chat_id=identity.chat_id,
                target_role=identity.target_role,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — fail closed, never let it escape
            logger.exception(
                "authz hook internal error (tool=%s role=%s) — denying",
                tool_name, role)
            return _deny(_DENY_INTERNAL)

    # Markers so the options-build wiring tests can identify the appended
    # matcher (without depending on the closure's name) and exercise the
    # display-name factory threaded through both AuthzDeps factory sites.
    _hook._casa_authz_role = role  # type: ignore[attr-defined]
    _hook._casa_authz_deps_factory = deps_factory  # type: ignore[attr-defined]
    return _hook
