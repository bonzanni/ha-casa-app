"""Durable per-artifact setup obligations (v0.112.0, v0.161.0 / #451).

A plugin that declares ``casa.setupTool`` gets its setup tool run
AUTOMATICALLY by CASA — never by an agent acting on a hand-back. Because
plugin MCP tools surface only on the plugin's target agents, Casa dispatches
a synthetic Casa-authored turn to the execution agent rather than calling the
tool itself.

v0.161.0 (#451) — ONE runner, released by a POSITIVE verdict
-----------------------------------------------------------
Until v0.160.0 two runners could execute a plugin's setup tool: this facility,
and an agent acting on the configurator's ``run_plugin_setup_tool`` hand-back.
Which one acted was classified at MUTATION time, and two attempts to make that
classification total failed adversarial review — because at mutation time there
is no third answer. A runner must be named *now*, and every hole both attempts
found was a case whose correct answer was "not yet".

So the hand-back is gone and this facility is the only runner. The model:

* **Obligation per (plugin, artifact_id)** — created LEVEL-TRIGGERED by the
  reconciler sweep for every resolved plugin declaring ``casa.setupTool``
  (:func:`ensure_obligation`). The generation key is the ``artifact_id``, so a
  new artifact is a new obligation; the three artifact-publishing sites
  (``plugin_add``, ``plugin_update``, bundled specialist plugins) need no hook
  of their own, and none can be missed.
* **Release requires a POSITIVE consent verdict for the exact artifact.** The
  reconciler seals one round per artifact whose membership is the union of the
  pending trigger and callback consent identities — possibly EMPTY, which is a
  real statement that this artifact needs no consent. An obligation with no
  sealed verdict HOLDS: absence of a round is never a permission (that was
  attempt 1's defect — it would dispatch before the reconcile opened the
  round). Holding is the third answer mutation-time routing could not express;
  it is visible in health and re-checked on every kick.
* **A denial refuses the obligation** (``status="refused"``) and never
  dispatches — the operator declined the endpoint. The way back is mechanical:
  while a consent for that artifact is pending again the sweep RE-ARMS the row
  (:func:`ensure_obligation`), so the operator's later Approve runs setup, as
  the denial note promises. That is also how a re-consent which re-mints a
  secret gets setup re-run on an unchanged artifact. ``refused`` is therefore a
  record of the last settlement rather than a permanent barrier — Casa's
  consent layer does not persist a denial either (an unacked consent stays
  pending; a pass asks it again unless its card timed out unanswered, which
  ``consent_reprompt`` re-issues), and the barrier that matters is that
  nothing dispatches without a release.
* **The setup tool is resolved at DISPATCH time**, live from the current
  manifest — which is why an update that changes ``casa.setupTool`` while
  leaving ``casa.callbacks`` byte-identical still runs the NEW tool (attempt
  2's missed run) without binding the setup contract into a consent identity.

Design (Sol+Terra design round + implementation rounds 1-3, 2026-07-24):

* **Round ledger, not ack counting**: every prompted consent registers an
  OPEN member with a fresh per-prompt NONCE (:func:`open_round`); terminal
  decisions mark members. Settlement = ALL members decided.
* **All-approved gate** (impl r3): the obligation is released only when every
  member is APPROVED. Any denial settles the round WITHOUT a release and
  tells the operator — the argument-free setup tool cannot distinguish
  approved from denied triggers, so a mixed round must not wire blindly.
* **Crash-safe approval recording** (impl r3): approvals are recorded
  SYNCHRONOUSLY inside the consent ack commit callback
  (:func:`record_approval_sync` — same yield-free step that persists the
  ack), and a BOOT RECOVERY SWEEP (:func:`_recover_and_settle`, first act of the
  worker) marks any still-open member whose identity has a persisted ack
  as approved with that ack's generation — a crash anywhere between ack
  persistence and settlement recovers on restart.
* **Prompt nonces** (impl r3): denials/expiries apply only when their
  nonce matches the member's CURRENT nonce — a late expiry callback from a
  superseded keyboard (re-prompt of the same identity) cannot decide the
  fresh prompt. Approvals are exempt: the persisted ack is ground truth.
* **Stale-artifact fencing** (impl r2): the decision path never replaces
  an existing round with a different artifact_id — only the prompt path
  (which runs solely from a live reconcile) starts a new-artifact round.
* **Re-consent re-arms the obligation** (v0.161.0): a pending consent for an
  artifact whose obligation is terminal bumps its ``gen`` and returns it to
  ``pending``/``awaiting_verdict``. The decision is driven by the reconciler's
  positive pending set, NOT by whether a prompt happened to mint a fresh nonce
  — that coupling lost setup after a denial plus a restart (a promptless pass
  opened the member, so the prompted pass deduped onto it and minted nothing)
  and could also re-arm with no keyboard able to settle the round. This
  replaces the v0.112.0 scheme of
  minting a new episode keyed by ``identity#gen`` plus consumed-key
  tombstones: creation is now driven solely by the LIVE registry sweep, so
  there is no replay path a tombstone would need to fence, and the row's
  identity is simply ``(plugin, artifact_id)``.
* **Exact-artifact binding (TOCTOU)**: the worker re-resolves the registry
  at dispatch time and marks the episode ``stale`` when the plugin was
  removed or superseded. (The residual dispatch→agent-turn window is an
  ACCEPTED, disclosed risk: seconds wide, and the tool is idempotent
  wiring whose current-artifact consent round re-runs setup regardless.)
* **Unambiguous tool binding**: exactly one server grant or the episode
  fails with a clear reason; verify blocks ambiguous plugins upstream.
* **Worker survivability**: per-episode isolation + self re-kick.
* **Terminal-state hygiene**: supersession prunes a plugin's older
  episodes; ``failed``/``stale`` decay out of health after 72h.
* **A removal is recorded on the row, and a same-download reinstall re-arms
  it** (#928 / INV-PLUG-020): ``retire_for_removed`` stamps the ``failed``
  row it keeps, and the sweep re-arms a stamped row — as a fresh attempt
  carrying the earlier failure — once the plugin resolves again, live and
  from a fresh read of the registry file, at the same artifact.
* **Delivery semantics (disclosed)**: ``dispatched`` means the turn was
  accepted by the in-process bus and the target agent will report the
  actual outcome to the operator — the durable retry contract covers
  consent-to-dispatch, not tool execution. User-facing claims are worded
  accordingly.
* **No plugin prose**: fixed Casa-authored template; only grammar-
  validated identifiers interpolated. The ``synthetic`` marker is a
  RESERVED provenance key external ingress cannot spoof.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, NamedTuple

import plugin_dispatch
from channels import OperatorNotifyBeforeStart

logger = logging.getLogger(__name__)

STORE_PATH = Path("/data/plugin-setup-episodes.json")
_SCHEMA_VERSION = 4
_MAX_DISPATCH_ATTEMPTS = 3
_RETRY_BACKOFF_S = (1.0, 5.0)
# impl r9 (Terra): a dispatch-time resolution-unavailable deferral schedules
# its own delayed re-kick at this interval, so recovery never depends on a
# coalesced reconcile kick that already fired. Bounded overall by
# _MAX_RESOLVE_DEFERRALS (the obligation goes stale after that many attempts).
_RETRY_INTERVAL_S = 5.0
_HEALTH_DECAY_S = 72 * 3600.0
# impl r7 (Sol): a released obligation whose registry resolution is UNAVAILABLE
# at DISPATCH time is retained and retried on later kicks; after this many
# failed attempts the plugin is evidently gone (uninstalled) and the obligation
# goes stale so it can't retry forever. v0.161.0: settlement no longer resolves
# the registry at all, so this bounds only the dispatch path.
_MAX_RESOLVE_DEFERRALS = 10
# #521: bounded re-dispatch budget for a RESIDENT-execution episode whose
# dispatched turn produced no positive evidence of the setup tool (not run,
# not listed by the session init). Each failure returns the row to `pending`
# (gate stays released) and the next reload/reconcile kick re-dispatches;
# past the bound the obligation fails with an operator note rather than
# looping through operator-visible synthetic turns forever.
_MAX_EXECUTION_RETRIES = 3

# #1010: the namespaced tool a specialist-target setup COURIER turn must call —
# the assistant's own delegation tool, as the SDK names it. A courier session
# never carries the specialist's setup tool, but it does carry this one, and
# whether the delegation went through is the only outcome the courier turn
# can evidence. Recorded on the row under its own key (never `expected_tool`,
# which feeds the ordinary-turn evidence watch — INV-PLUG-023 excludes a
# specialist target from settlement, and this name must never open that door).
_COURIER_TOOL = "mcp__casa-framework__delegate_to_agent"
# The only member states a round may carry. Anything else is unreadable, and an
# unreadable state must never be counted as a DECISION — settlement requires a
# positive "approved", it does not infer one from "neither open nor denied".
_MEMBER_STATES = ("open", "approved", "denied")
# The one `_compose` failure that a registry mutation can REPAIR, so it must not
# be terminal (see _run_episode). Matched as a substring of the reason
# `plugin_dispatch.compose` returns.
_MUTABLE_COMPOSE_FAILURE = "no resident or specialist target"

# Wired by casa_core at boot. All optional — absent seams degrade to logging.
_dispatch: Callable[[str, str, dict], Awaitable[bool]] | None = None
_notify_operator: Callable[[str], Awaitable[None]] | None = None
_resolve_registry_entry: Callable[[str], Any] | None = None
# #928: ``(plugin) -> entry | None`` from a FRESH read of the registry file —
# not the cached snapshot ``_resolve_registry_entry`` serves, which is
# refreshed only by the reload a removal runs AFTER it has committed and
# stamped the row. See ``_resolves_reinstalled``.
_registry_entry_fresh: Callable[[str], Any] | None = None
_ack_lookup: Callable[[str], str | None] | None = None
_routes_live: Callable[[str], bool] | None = None
# #803: ``() -> (published, generation) | None`` over the APPLIED routing
# overlays (None = no runtime registry bound). See ``_applied_routing_state``.
_applied_routing: "Callable[[], tuple[bool, int] | None] | None" = None
_secrets_ready: Callable[[str], bool] | None = None
_execution_ready: Callable[[str, str, str], "bool | None"] | None = None
_courier_ready: Callable[[str, str], bool] | None = None
_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

_lock: asyncio.Lock | None = None
_worker_task: asyncio.Task | None = None
_retry_task: asyncio.Task | None = None
_kick: asyncio.Event | None = None

#: #1014: operator notes the channel could not take yet (see :func:`_note`).
#: In memory only — a restart before delivery loses them. Entries are added
#: ONLY by :func:`_owe`, which keeps a pump alive while any is owed.
_owed_notes: "list[_OwedNote]" = []
_note_pump_task: asyncio.Task | None = None
_NOTE_RETRY_INTERVAL_S = 5.0
_note_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


def _now() -> float:
    return time.time()


def configure(*, dispatch, notify_operator, resolve_registry_entry,
              ack_lookup=None, routes_live=None, applied_routing=None,
              secrets_ready=None, execution_ready=None,
              courier_ready=None, registry_entry_fresh=None,
              sleep=asyncio.sleep) -> None:
    """casa_core boot wiring. Idempotent. ``ack_lookup(identity)`` returns
    the persisted ack's approval generation (or None) — the boot recovery
    sweep's ground truth. ``routes_live(plugin)`` reports whether the
    plugin's triggers are ROUTED (impl r4, Sol): the worker holds a pending
    episode until the route overlay is live, so the external service is
    never pointed at an unrouted endpoint; reconciles call :func:`kick` to
    retry the gate. ``secrets_ready(plugin)`` (#423) reports whether every
    env var the plugin's ``.mcp.json`` references is resolved in the
    effective environment: the worker holds a pending episode until then,
    so the setup tool never runs against an MCP server spawned with literal
    ``${VAR}`` placeholders; plugin_env reloads call :func:`kick`.
    ``execution_ready(role, plugin, artifact_id)`` (#423 r2) reports whether
    the EXECUTING agent's next session build will carry the episode's exact
    artifact — an agent whose published binding was built while the plugin
    was env-withheld keeps excluding it until an agent reload, and a
    dispatch into that session would consume the episode against a session
    without the tool; agent reloads call :func:`kick`. None says there is
    no such agent.
    ``courier_ready(courier, specialist)`` (#1051) reports whether the
    courier resident's LIVE delegation list declares the specialist: a
    specialist-target episode holds until it does, since the delegation ACL
    refuses the courier's call before then and each refusal spends an
    execution retry; every successful reload refreshes that list and then
    calls :func:`kick`. ``applied_routing()``
    (#803) reports the APPLIED routing overlays as ``(published, generation)``
    or ``None`` when no runtime registry is bound: the worker reads it before
    the route recomputation and again, yield-free, before the send, and
    DEFERS (its own timer) on a standing unavailable marker, on any
    publication that landed in between, or on a read that raised.
    ``registry_entry_fresh(plugin)`` (#928) returns the plugin's registry
    entry from a FRESH read of the registry file, or None when the file is
    unreadable, invalid, or does not list it: the sweep consumes a removal
    mark only when both this and ``resolve_registry_entry`` show the same
    artifact installed, so a pass that pinned a pre-removal snapshot cannot
    re-arm a plugin that is gone. Absent, no mark is ever consumed."""
    global _dispatch, _notify_operator, _resolve_registry_entry
    global _ack_lookup, _routes_live, _applied_routing, _secrets_ready
    global _execution_ready, _courier_ready, _registry_entry_fresh
    global _sleep, _lock, _kick, _note_pump_task
    _dispatch = dispatch
    _notify_operator = notify_operator
    _resolve_registry_entry = resolve_registry_entry
    _registry_entry_fresh = registry_entry_fresh
    _ack_lookup = ack_lookup
    _routes_live = routes_live
    _applied_routing = applied_routing
    _secrets_ready = secrets_ready
    _execution_ready = execution_ready
    _courier_ready = courier_ready
    _sleep = sleep
    # #1014: a configure is a boot — nothing owed survives it, and a pump
    # bound to an earlier loop is never awaited again.
    _owed_notes.clear()
    _note_pump_task = None
    if _lock is None:
        _lock = asyncio.Lock()
    if _kick is None:
        _kick = asyncio.Event()


# ---------------------------------------------------------------------------
# Store: {"schema_version", "rounds": {plugin: {"artifact_id", "members":
#   {identity: {"state", "gen", "nonce"}}}}, "episodes": [...]}
#
# An "episode" row is the durable per-artifact SETUP OBLIGATION:
#   {"id", "plugin", "artifact_id", "gen": int,
#    "status": "pending"|"dispatched"|"failed"|"stale"|"refused",
#    "gate": "awaiting_verdict"|"released",
#    "attempts", "resolve_deferrals", "approved_identities",
#    "created_ts", "updated_ts", "last_error",
#    optional: "execution_retries", "expected_tool",
#    "removed_ts" (#928: a float stamped by `retire_for_removed` on a
#      `failed`/`stale` row it retains — the plugin was removed while the
#      row stood; the sweep consumes it, see `ensure_obligation`),
#    "previous_failure" (#928: one flat snapshot of the failed attempt a
#      same-artifact re-arm replaced, carried for the status tool),
#    "dispatch_outcome" (#1183: "tool_ran" | "delegated", written by
#      `report_dispatch_outcome` on the arm that consumed a `dispatched` row
#      and removed from a row the same report returns to `pending`/`failed`;
#      read only by the status tool — never by settlement, the evidence watch
#      or `dispatch_still_owed`, which key on `settled_by`),
#    "held_for" (#1746: "link" while a `pending` row is held only because
#      its courier cannot delegate to the specialist yet; `_update_episode`
#      drops it from every update that does not pass it again, and a row
#      without it is not held for the link)}
# There is at most ONE row per plugin — its CURRENT artifact's obligation.
# ---------------------------------------------------------------------------

#: The damage classes a read can report, and the only ones a persisted
#: ``reset`` record may carry (#747). ``unreadable``: the file exists but the
#: bytes could not be read (a permission, a directory, an I/O error).
#: ``malformed``: the bytes were read but are not a valid store (parse, shape
#: or schema). ``incomplete``: the store was valid but at least one episode
#: row was not a readable episode — not a mapping, or a mapping without the
#: fields that make it one (:func:`_readable_episode`) — and was dropped; the
#: readable rows are kept.
_DAMAGE_CLASSES = ("unreadable", "malformed", "incomplete")


class StoreRead(NamedTuple):
    """One point-in-time read of the store (#747, INV-PLUG-015).

    ``data`` is exactly what :func:`_load` returns — the canonical store, reset
    to empty on ``unreadable``/``malformed`` damage, normalized on
    ``incomplete``. ``damage`` is ``None`` for a readable store and for an
    ABSENT one (absence is ordinary — a box that never ran a plugin setup — and
    must not start disclosing damage), one of :data:`_DAMAGE_CLASSES` while
    the damage stands, or ``"reset"`` when the store is readable and carries a
    well-formed, unexpired ``reset`` record. ``reset`` is that record.

    Every writer does ``_load()`` then ``_save()``, so the first writer after
    damage REPLACES the damaged file with a valid empty one — before any
    reporting surface may have observed it. The fact of that replacement
    therefore travels IN ``data``: on damage the returned store carries a
    ``reset`` record, and the writer's own save persists it as a side effect
    of its own write. The record is honoured for :data:`_HEALTH_DECAY_S` — the
    window a failed setup stays in health — and pruned by the next writer after
    that. No process-global "last load failed" flag: it would race unrelated
    reads by the worker and the status tool.
    """
    data: dict
    damage: str | None
    reset: dict | None


class EpisodesRead(NamedTuple):
    """:func:`read_episodes`'s result: the rows plus the read's damage."""
    rows: list
    damage: str | None
    reset: dict | None


def _empty(reset: dict | None = None) -> dict:
    data: dict = {"schema_version": _SCHEMA_VERSION, "rounds": {},
                  "episodes": []}
    if reset is not None:
        data["reset"] = reset
    return data


def _reset_record(damage: str) -> dict:
    return {"damage": damage, "ts": _now()}


def _finite(value: Any) -> float | None:
    """A store value as a FINITE float, or None — total: never raises. Every
    number read out of the store passes through here. Three review rounds each
    found one more conversion that could raise on a hand-edited value (a
    `float()` on a non-number, then an int too large for a float, then
    `math.isfinite()` on that same int), so there is now one conversion, and it
    accepts only a real int/float (never a bool) that becomes a finite float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except Exception:  # noqa: BLE001 — OverflowError on a huge int, anything
        return None
    return out if math.isfinite(out) else None


def _iso_utc(ts: Any) -> str | None:
    """A renderable UTC timestamp, or None — never raises."""
    try:
        return datetime.fromtimestamp(ts, timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _valid_reset(record: Any) -> dict | None:
    """The persisted ``reset`` record, normalized, when it is well-formed AND
    still inside the decay window; None otherwise (the caller drops it, and
    the next writer prunes it). Well-formed means exactly one of the generated
    damage classes and a non-boolean, finite, renderable timestamp — a record a
    hand edit or a partial write left in any other shape is ignored rather than
    rendered, because a renderer that raises inside the health merge would
    erase every setup row from the report."""
    if not isinstance(record, dict):
        return None
    damage = record.get("damage")
    if damage not in _DAMAGE_CLASSES:
        return None
    ts = _finite(record.get("ts"))
    if ts is None or _iso_utc(ts) is None:
        return None
    if ts < _now() - _HEALTH_DECAY_S:
        return None
    return {"damage": damage, "ts": ts}


def _read_store() -> StoreRead:
    """The one protected read every reader shares (#747). Never raises."""
    read = _read_store_bytes()
    _publish_watch(read.data)
    return read


# #1003: the in-memory watch that keeps `settle_from_tool_evidence` I/O-free
# and resolver-free on the common path. It is the set of composed setup-tool
# names carried by released, unsettled rows (`expected_tool`, captured on the
# row at release and at dispatch — an artifact is immutable, so the name
# cannot drift for that row). DERIVED from the store: recomputed from the
# data every LOOP-THREAD read returns and every `_save` persists, never
# maintained by hand. A read on another thread (the status tool, health
# regeneration) never publishes: its snapshot may predate a release the loop
# has since written, and publishing it would read "no candidate" while a
# released row exists (diff round 2, Astra S1). Keyed by STORE_PATH so a
# re-pointed store (tests) starts unknown.
# #1052: a third member, the plugin names of the terminal rows a later run
# can clear (`_terminal_candidate`). A specialist-target row carries no
# `expected_tool` once its courier was dispatched, so the prefilter for those
# is the executing session's own binding meeting one of these names.
_WATCH: "tuple[Path, frozenset[str], frozenset[str]] | None" = None

#: #1052: the terminal statuses whose note asks the operator to run the setup
#: by hand, and which a later successful run of the setup tool therefore
#: clears. ``refused`` is not one: a consent decision is its way back.
_CLEARABLE_TERMINAL = ("failed", "stale")


def _terminal_candidate(r: dict) -> bool:
    """#1052: a released, unsettled ``failed``/``stale`` row of the CURRENT
    installation — a row stamped ``removed_ts`` describes an installation that
    is gone, and the reinstall sweep owns it (INV-PLUG-020)."""
    return (r.get("status") in _CLEARABLE_TERMINAL
            and r.get("gate") == "released" and not r.get("settled_by")
            and _removal_mark(r) is None)


def _watch_from(data: dict) -> frozenset[str]:
    """Composed setup-tool names of the rows turn evidence can settle: the
    released, unsettled `pending`/`dispatched` rows, and the terminal rows a
    later run clears (#1052)."""
    return frozenset(
        r["expected_tool"] for r in data.get("episodes", [])
        if isinstance(r, dict) and isinstance(r.get("expected_tool"), str)
        and r["expected_tool"]
        and ((r.get("status") in ("pending", "dispatched")
              and r.get("gate") == "released" and not r.get("settled_by"))
             or _terminal_candidate(r)))


def _terminal_plugins_from(data: dict) -> frozenset[str]:
    """#1052: plugin names of the terminal rows a later run clears."""
    return frozenset(
        r["plugin"] for r in data.get("episodes", [])
        if isinstance(r, dict) and isinstance(r.get("plugin"), str)
        and _terminal_candidate(r))


def _on_loop_thread() -> bool:
    """Whether this thread runs the event loop (a `to_thread` worker has no
    running loop of its own)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _publish_watch(data: dict) -> None:
    global _WATCH
    if not _on_loop_thread():
        return
    try:
        _WATCH = (STORE_PATH, _watch_from(data),
                  _terminal_plugins_from(data))
    except Exception:  # noqa: BLE001 — a derived index must never raise
        _WATCH = None


def _read_store_bytes() -> StoreRead:
    try:
        raw = STORE_PATH.read_bytes()
    except FileNotFoundError:
        return StoreRead(_empty(), None, None)
    except OSError:
        logger.exception("plugin-setup-episodes store unreadable — resetting")
        rec = _reset_record("unreadable")
        return StoreRead(_empty(rec), "unreadable", rec)
    try:
        # Decoding is INSIDE the malformed guard: UnicodeDecodeError is a
        # ValueError, not an OSError, so bytes that are not UTF-8 are a
        # malformed store, never a raise out of a reader that must not raise.
        data = json.loads(raw.decode("utf-8"))
        if (not isinstance(data, dict)
                or not isinstance(data.get("episodes"), list)):
            raise ValueError("malformed store")
        # Fail-closed on any other stored version (there is no migration
        # machinery pre-1.0): reset to empty and let the reconciler re-seal
        # rounds and re-derive obligations from live registry state.
        if int(data.get("schema_version") or 0) != _SCHEMA_VERSION:
            raise ValueError(
                f"unsupported schema_version {data.get('schema_version')!r}")
        data.setdefault("rounds", {})
        before = len(data["episodes"])
        _normalize(data)
        dropped = before - len(data["episodes"])
    except Exception:  # noqa: BLE001 — a corrupt store must not brick boot
        logger.exception("plugin-setup-episodes store unreadable — resetting")
        rec = _reset_record("malformed")
        return StoreRead(_empty(rec), "malformed", rec)
    if dropped:
        # Row-level loss: the readable rows stay (exactly as _normalize left
        # them) and the loss is recorded. Round-ledger repairs are NOT damage:
        # a dropped round establishes nothing and the reconciler re-seals it
        # from live state — repair, not history loss — so they stay logged
        # rather than reported.
        rec = _reset_record("incomplete")
        data["reset"] = rec
        return StoreRead(data, "incomplete", rec)
    rec = _valid_reset(data.get("reset"))
    if rec is None:
        data.pop("reset", None)
        return StoreRead(data, None, None)
    data["reset"] = rec
    return StoreRead(data, "reset", rec)


def _load() -> dict:
    """Compatibility wrapper for the eleven store writers/readers: never
    raises, always the canonical store (plus the optional ``reset`` record,
    which every caller ignores and every writer carries forward)."""
    return _read_store().data


#: The statuses an obligation row may carry (the store comment above). A row
#: whose status is anything else has no readable STATE: every state-reading
#: consumer misclassifies it — `ensure_obligation` reads it as terminal and
#: settled (so setup is silently never owed again), `health_issues` and the
#: worker as nothing.
_EPISODE_STATUSES = ("pending", "dispatched", "failed", "stale", "refused")


def _readable_episode(row: Any) -> bool:
    """Whether a stored row is an episode the code can identify, classify and
    write back to (candidate review, sol S2). Three fields are essential, and
    only three — derived from what the consumers require, not from the row
    template:

    * ``plugin``, a non-empty string — the row's identity: `_row_for`,
      `retire_for_removed`, the supersession in `ensure_obligation`, the
      health merge's registered-name filter on `health_issues()`'s `plugin`,
      and ``ep["plugin"]`` in `_run_episode`. Without it a row is never
      matched, superseded or retired, is filtered out of the standing report,
      renders as "a plugin", and raises in the worker.
    * ``status``, one of :data:`_EPISODE_STATUSES` — the row's state: the
      ``pending`` filter, `health_issues`, `ensure_obligation`,
      `_settle_locked`, `report_dispatch_outcome`.
    * ``id``, a non-empty string — the handle every write-back is keyed by:
      `_update_episode`, ``ep["id"]`` throughout `_run_episode`,
      `report_dispatch_outcome`. A released row without one raises on every
      kick, and `_worker_pass`'s isolation arm calls
      ``_update_episode(ep.get("id") or "")``, which matches nothing — it is
      never repaired and never completes.

    A mapping missing any of them is not an episode: keeping it presented
    damage as history (``{}`` rendered as "a plugin: setup is unknown" with no
    disclosure) and the next writer persisted it. Every other field is
    tolerated or repaired — a malformed ``updated_ts`` reads as oldest
    (`_stamp`), a missing ``artifact_id`` is superseded by the next sweep, a
    missing ``gate`` holds — because dropping a valid pending obligation over
    a non-essential field would lose setup, which the gate review ruled
    against. Dropping one of the three loses nothing: `ensure_obligation`
    re-creates the obligation with a handle. Total: never raises."""
    return (isinstance(row, dict)
            and isinstance(row.get("plugin"), str) and bool(row["plugin"])
            and isinstance(row.get("id"), str) and bool(row["id"])
            and row.get("status") in _EPISODE_STATUSES)


def _normalize(data: dict) -> None:
    """Repair a structurally corrupt store in memory (the next :func:`_save`
    persists it). Corruption defense, not version migration — idempotent and
    version-independent."""
    # Normalise the WHOLE round structure, every level, on every load.
    #
    # Three consecutive review rounds found this one level deeper each time —
    # malformed episode rows, then the `rounds` container, then an individual
    # round's `members`. Every instance had the same two failure modes: an
    # attribute access raising inside a swallowing `except` (so nothing repaired
    # the shape, it persisted across loads, and EVERY plugin's settlement sweep
    # aborted), or a missing key defaulting permissively (a round with no
    # `verdict` read as AUTHORITATIVE and released an obligation the reconciler
    # never sealed). So this validates the shape structurally rather than
    # guarding each access site.
    #
    # A round that cannot be read is DROPPED, not repaired: it establishes
    # nothing, and the reconciler seals a fresh one on the next pass. Dropping is
    # also the fail-closed direction — a dropped round means "no verdict yet".
    rounds = data.get("rounds")
    if not isinstance(rounds, dict):
        if rounds is not None:
            logger.warning("setup-round container was %s, not a mapping — "
                           "resetting it", type(rounds).__name__)
        data["rounds"] = {}
    else:
        clean: dict = {}
        for plugin, rnd in rounds.items():
            if (not isinstance(plugin, str) or not isinstance(rnd, dict)
                    or not isinstance(rnd.get("artifact_id"), str)
                    or not isinstance(rnd.get("members"), dict)):
                logger.warning("dropping unreadable setup round (plugin=%r)",
                               plugin)
                continue
            # A member that cannot be read makes the WHOLE round unreadable.
            # Dropping just the member (the first attempt) was worse than
            # useless: it PRESERVED the round's authority while deleting its
            # membership, turning a members-bearing round into an authoritative
            # ZERO-member one — which is the positive assertion "this artifact
            # needs no consent", and released setup with nothing approved.
            # Normalisation must not manufacture a verdict; drop the round and
            # let the reconciler seal a fresh one from live state.
            if any(not isinstance(i, str) or not isinstance(m, dict)
                   for i, m in rnd["members"].items()):
                logger.warning("dropping setup round with an unreadable member "
                               "(plugin=%s)", plugin)
                continue
            members = {}
            for i, m in rnd["members"].items():
                if m.get("state") not in _MEMBER_STATES:
                    # An unreadable state becomes OPEN, never a decision. Open is
                    # the self-healing direction: it blocks settlement (so no
                    # release is inferred from it), and the reconciler either
                    # re-seals the member with a fresh nonce if the consent is
                    # still pending, or prunes it if it is not.
                    logger.warning("member state %r unreadable — treating as "
                                   "open (plugin=%s)", m.get("state"), plugin)
                    m["state"] = "open"
                members[i] = m
            rnd["members"] = members
            # A round whose authority cannot be read is NOT authoritative.
            # `is True` rather than `bool(...)`: coercion made every truthy value
            # authoritative, so a persisted `"verdict": "false"` released setup.
            # Only the exact boolean the sealer writes counts.
            rnd["verdict"] = rnd.get("verdict") is True
            clean[plugin] = rnd
        data["rounds"] = clean
    # DROP structurally corrupt rows, on every load and at every version. The
    # store-level guard only checks that `episodes` is a list, so one non-dict
    # element (a partial write, a hand-edit) used to survive and then raise on
    # the first `e.get(...)` in `_row_for` / `episodes()` / `health_issues()` —
    # stranding EVERY plugin's setup and breaking health regeneration, with the
    # "a corrupt store must not brick boot" recovery never reached because the
    # store parsed fine.
    # A MAPPING that is not an episode (candidate review, sol S2) is the same
    # class one level down: `{}` raised nowhere, so it was kept, read as an
    # undamaged store, rendered by the status tool as "a plugin: setup is
    # unknown" with no disclosure, and written back by the next writer. What
    # makes a row an episode is decided in ONE place, `_readable_episode`; the
    # count of dropped rows — mapping or not — is what `_read_store`
    # classifies as `incomplete`.
    rows = data.get("episodes")
    if isinstance(rows, list):
        kept = [r for r in rows if _readable_episode(r)]
        if len(kept) != len(rows):
            logger.warning("dropped %d malformed setup-obligation row(s)",
                           len(rows) - len(kept))
        data["episodes"] = kept


def _save(data: dict) -> None:
    # GHSA-569r-7crq-xr43: was a hand-rolled temp-file replace, which landed the
    # file at the umask default (0644) and so let every engagement uid read the
    # plugin setup transcripts. Routed through atomic_io both to get the private
    # mode and to gain the fsync/rename durability this path never had.
    from atomic_io import PRIVATE, atomic_write_json
    atomic_write_json(STORE_PATH, data, indent=1, mode=PRIVATE)
    _publish_watch(data)


def read_episodes(status: str | None = None) -> EpisodesRead:
    """The rows plus the read's availability (#747). One read; the rows and
    the damage describe the same bytes."""
    read = _read_store()
    rows = [e for e in read.data["episodes"]
            if status is None or e.get("status") == status]
    return EpisodesRead(rows, read.damage, read.reset)


def episodes(status: str | None = None) -> list[dict]:
    return read_episodes(status).rows


def damage_sentence(read: "EpisodesRead | StoreRead", *,
                    precise: bool = True) -> str | None:
    """One operator-facing sentence for a read's damage, or None when there is
    none. The ONE renderer both reporting surfaces use. ``precise=False`` is
    the standing health row's form: identical for live damage and for a
    persisted reset, so the row a regeneration writes does not depend on
    whether the kicked worker has persisted the record yet. ``precise=True``
    is the status tool's form, read live at call time, and alone carries the
    class and the timestamp. Never raises."""
    if read.damage is None:
        return None
    if not precise:
        return ("the plugin setup history could not be read; entries recorded "
                "before the damage are lost")
    if read.damage == "reset":
        rec = read.reset or {}
        cls = rec.get("damage") or "earlier"
        when = _iso_utc(rec.get("ts"))
        at = f" at {when}" if when else ""
        return (f"the plugin setup history was reset after {cls} damage{at}, "
                "so entries recorded before then are lost")
    return f"the plugin setup history could not be read ({read.damage})"


def _stamp(value: Any) -> float:
    """``updated_ts`` as a number, tolerating anything a hand-edited row holds
    (the status tool's `_status_sort_key` rule). A malformed stamp reads as the
    OLDEST time rather than raising: a raise here used to be swallowed by the
    health merge, which then published no setup row at all — hiding a valid
    pending obligation sitting beside the bad row — and, since this function
    is the standing surface's damage disclosure, no global row either. Reading
    the stamp as oldest decays a terminal row and keeps a pending one, which is
    the direction that loses nothing an operator needs."""
    stamp = _finite(value) if value else 0.0
    return 0.0 if stamp is None else stamp


#: What :func:`_load_hold` answers. The last two follow the role.
_SECRETS_HOLD = "waiting for plugin secrets"
_RELOAD_HOLD = ("must be reloaded to load this plugin before its setup "
                "can run")
_UNAVAILABLE_HOLD = "is not available to run this plugin's setup"
#: What releases before 0.397.2 stored for the reload hold, whatever its cause.
_EARLIER_RELOAD_HOLD = "waiting for target agent reload"


def _load_hold(ep: dict, entry: dict) -> str | None:
    """Why the agent that runs this setup could not load the plugin now, or
    None. Read-only. Both checks fail CLOSED on a raising seam, like the
    routes gate.

    #423: first the plugin's required env vars must be resolved in the
    effective environment — the consent round can settle while the installing
    engagement is still wiring secrets, and a setup MCP server spawned before
    plugin_env reload runs with literal ${VAR} placeholders (observed live:
    an OAuth URL with client_id=${GMAIL_CLIENT_ID}).

    #423 r2 (Sol 1 / Terra 1): that is necessary but not sufficient — a
    RESIDENT executes in a long-lived Agent that may still hold a binding
    snapshot built while the plugin was env-withheld, and bus acceptance marks
    the episode dispatched, permanently consuming the automatic setup against
    a session without the tool. Hold until that resident's next session build
    carries this exact artifact, which takes the agent's own reload; that is
    what the reason asks for. An agent that is not there, or whose check
    failed, is only said to be unavailable: no reload is known to help. r3 (Terra r2-1): the SPECIALIST branch is
    exempt — specialists are not boot-registered runtime agents; they build
    options fresh per delegation against the current environment (the
    specialist builder withholds env-unresolved plugins), so a resident-binding
    check would strand a specialist-only episode forever."""
    plugin = ep["plugin"]
    if _secrets_ready is not None:
        try:
            ready = bool(_secrets_ready(plugin))
        except Exception:  # noqa: BLE001
            logger.exception("episode %s: secrets_ready check failed",
                             ep["id"])
            ready = False
        if not ready:
            return _SECRETS_HOLD
    if _execution_ready is not None:
        tier, role = plugin_dispatch.execution_target(entry)
        if tier == "resident":
            try:
                ready = _execution_ready(role, plugin, ep["artifact_id"])
            except Exception:  # noqa: BLE001
                logger.exception("episode %s: execution_ready check failed",
                                 ep["id"])
                ready = None
            if ready is None:
                return f"{role} {_UNAVAILABLE_HOLD}"
            if not ready:
                return f"{role} {_RELOAD_HOLD}"
    return None


def _standing_reason(ep: dict) -> str:
    """The row's recorded reason, with a :func:`_load_hold` one read again: a
    reload writes the health report before the worker looks at the episode, so
    the recorded one names what the reload may just have changed."""
    reason = ep.get("last_error") or ""
    if ep.get("status") != "pending" or not isinstance(reason, str) or not (
            reason in (_SECRETS_HOLD, _EARLIER_RELOAD_HOLD)
            or reason.endswith((_RELOAD_HOLD, _UNAVAILABLE_HOLD))):
        return reason
    resolved_ok, entry = _resolve_entry(ep.get("plugin") or "")
    if not resolved_ok or entry.get("artifact_id") != ep.get("artifact_id"):
        return reason
    return _load_hold(ep, entry) or ""


def health_issues() -> list[dict]:
    """Non-terminal-success obligations for plugin-health regeneration.
    ``failed``/``stale``/``refused`` rows decay after
    :data:`_HEALTH_DECAY_S`; ``pending`` never decays (actionable until
    dispatched — including an obligation still HOLDING for a consent verdict,
    which is precisely the state an operator needs to see when no DM was
    reachable to prompt them). A ``pending`` row held only for its courier's
    link to the specialist (``held_for == "link"``) is reported as
    ``setup_episode_awaiting_link``."""
    out = []
    cutoff = _now() - _HEALTH_DECAY_S
    read = read_episodes()
    for e in read.rows:
        st = e.get("status")
        if st == "pending" or (
                st in ("failed", "stale", "refused")
                and _stamp(e.get("updated_ts")) >= cutoff):
            if st == "pending" and e.get("held_for") == "link":
                st = "awaiting_link"
            out.append({
                "kind": f"setup_episode_{st}",
                "plugin": e.get("plugin"),
                # #653 r1: which ARTIFACT's obligation this was. A terminal
                # `failed` row is superseded only by a new artifact, and
                # `retire_for_removed` stamps rather than converts it (#928),
                # so it outlives both the artifact and the installation until
                # the sweep re-arms it; the health merge needs this to tell a
                # current failure from a previous artifact's. Consumed for FILTERING
                # only — it is deliberately not carried onto the emitted issue,
                # because artifact_id is part of the health fingerprint and
                # adding it there would re-announce every already-notified
                # setup row exactly once.
                "artifact_id": e.get("artifact_id"),
                "episode": e.get("id"),
                "detail": _standing_reason(e),
            })
    if read.damage is not None:
        # #747 / INV-PLUG-015: one registry-GLOBAL row (``plugin="*"``, the
        # established spelling) so the standing report says the history is
        # unavailable rather than silently erasing every setup row. Its
        # fingerprint is the same for live damage and for a persisted reset,
        # so the live->reset transition re-announces nothing.
        out.append({
            "kind": "setup_history_unavailable",
            "plugin": "*",
            "artifact_id": None,
            "episode": None,
            "detail": damage_sentence(read, precise=False),
        })
    return out


# ---------------------------------------------------------------------------
# Obligations
# ---------------------------------------------------------------------------

def _row_for(data: dict, plugin: str,
             artifact_id: str | None = None) -> dict | None:
    """The plugin's obligation row, optionally required to be for a specific
    artifact. At most one row exists per plugin."""
    for e in data["episodes"]:
        if e.get("plugin") != plugin:
            continue
        if artifact_id is not None and e.get("artifact_id") != artifact_id:
            continue
        return e
    return None


def _new_row(plugin: str, artifact_id: str, gen: int) -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "plugin": plugin,
        "artifact_id": artifact_id,
        "gen": gen,
        "status": "pending",
        "gate": "awaiting_verdict",
        "attempts": 0,
        "resolve_deferrals": 0,
        "approved_identities": [],
        "created_ts": _now(),
        "updated_ts": _now(),
    }


def _removal_mark(row: dict) -> float | None:
    """The stamp `retire_for_removed` leaves on a row it retains, read
    STRICTLY: a finite number, or nothing. A hand-edited non-number reads as
    "not marked" — the direction that changes nothing (no retry is granted by
    a value nobody wrote)."""
    return _finite(row.get("removed_ts"))


def _previous_failure_for(row: dict) -> dict | None:
    """What a fresh same-artifact row carries about the attempt it replaces
    (#928). A removal-marked ``failed`` row becomes a NEW flat snapshot — the
    facts the status tool needs to say what the earlier installation failed on;
    any other replaced row hands on the snapshot it already carries (a second
    removal before the retry settled must not lose it); a malformed snapshot
    is dropped rather than propagated. At most one, never a chain."""
    if row.get("status") == "failed" and _removal_mark(row) is not None:
        return {
            "episode": row.get("id"),
            "artifact_id": row.get("artifact_id"),
            "gen": row.get("gen"),
            "last_error": row.get("last_error") or "",
            "execution_retries": row.get("execution_retries") or 0,
            "failed_ts": row.get("updated_ts"),
            "removed_ts": _removal_mark(row),
        }
    prev = row.get("previous_failure")
    return dict(prev) if isinstance(prev, dict) else None


def _resolves_reinstalled(plugin: str, artifact_id: str) -> bool:
    """Whether the plugin is installed at this exact artifact RIGHT NOW, by
    both resolutions this module can make (#928, seam round): the cached
    snapshot the worker also reads, AND a fresh read of the registry file.
    The second is what makes a removal mark safe to consume: the removal stamps
    the row in the settlement that completes before its reload, and only that
    reload refreshes the snapshot, so a sweep overlapping that window still
    sees the removed plugin resolve from the cache. Absent hooks, a raise, an unreadable or
    invalid file, a missing entry or another artifact all answer False — the
    row is RETAINED as it is and the next sweep asks again."""
    resolved_ok, entry = _resolve_entry(plugin)
    if (not resolved_ok or not isinstance(entry, dict)
            or entry.get("artifact_id") != artifact_id):
        return False
    if _registry_entry_fresh is None:
        return False
    try:
        fresh = _registry_entry_fresh(plugin)
    except Exception:  # noqa: BLE001 — decline, never raise into the sweep
        logger.exception("fresh registry read failed (plugin=%s)", plugin)
        return False
    return isinstance(fresh, dict) and fresh.get("artifact_id") == artifact_id


def ensure_obligation(*, plugin: str, artifact_id: str,
                      consent_pending: bool = False) -> bool:
    """Ensure a durable setup obligation exists for this EXACT artifact, and
    report whether one is now awaiting a consent verdict.

    Called by the reconciler sweep for every resolved plugin declaring
    ``casa.setupTool`` — level-triggered, so all three artifact-publishing
    sites are covered without a hook of their own. A row for a DIFFERENT
    artifact is superseded (the new artifact's own verdict owns it now).

    ``consent_pending`` says whether the reconciler currently sees an
    UNACKED consent for this exact artifact. A terminal row plus a pending
    consent means setup is owed again — the consent can still be approved (on
    a card this pass posts, or on one ``consent_reprompt`` re-issues), and an
    approval must be able to run setup — so the row is RE-ARMED
    to ``pending`` with the next generation. That is what makes a
    revoked-then-reapproved trigger re-run setup on an unchanged artifact,
    whose secret is re-minted and would otherwise leave the external service
    holding a stale credential; and it is what lets an approval after a denial
    do what the operator note promises.

    Re-arming is decided HERE, from the reconciler's positive pending set —
    never from whether :func:`open_round` happened to mint a fresh nonce. That
    earlier coupling failed in both directions: a promptless pass would open a
    member and then a prompted pass would dedupe onto it, minting nothing and
    never re-arming (setup lost after a denial + restart); while a peer
    reconciler could re-arm and open a member with no keyboard to settle it.

    Returns True iff there is now a ``pending`` obligation for
    ``artifact_id``, i.e. the caller should seal a verdict for it. A terminal
    row with no pending consent returns False, so a settled artifact stops
    generating verdict churn on every reconcile.

    #928 / INV-PLUG-020: a row `retire_for_removed` stamped (``removed_ts``)
    belongs to an installation the operator REMOVED; the plugin resolving here
    again at the SAME artifact means it was reinstalled from the same download,
    and setup is owed afresh — a ``failed`` row's exhausted budget was that
    installation's, not this one's. So a marked ``failed``/``stale`` row is
    re-armed like a ``stale`` one, on ONE extra condition: both the cached
    snapshot and a fresh read of the registry file must list this artifact
    (:func:`_resolves_reinstalled`) — a pass that pinned a pre-removal
    snapshot, or one racing the removal's own reload, may not consume the
    mark. A marked row that fails that check is left exactly as it is
    (returns False), whatever ``consent_pending`` says: the consent the
    removal revoked cannot be pending for a plugin that is gone. The fresh row
    carries no mark, so the re-arm happens once; it carries the replaced
    failure as ``previous_failure`` (:func:`_previous_failure_for`) so the
    status tool can still say what the earlier installation failed on.

    SYNCHRONOUS + yield-free. Never raises."""
    try:
        data = _load()
        row = _row_for(data, plugin)
        if row is not None and row.get("artifact_id") == artifact_id:
            stale_release = (row.get("status") == "pending"
                             and row.get("gate") == "released")
            if row.get("status") == "pending" and not stale_release:
                # Already owed and unconcluded — nothing to reset.
                return True
            # A `stale` row means the DISPATCH path exhausted its bounded retries
            # without resolving the plugin, and concluded it was gone. This call
            # refutes that: it comes from the reconciler sweep, which only asks
            # about a plugin it just RESOLVED and which still declares
            # `casa.setupTool`. Re-arm regardless of whether a consent is pending
            # — a transient registry outage during the dispatch window would
            # otherwise strand an already-released obligation for good, because
            # by then every consent is acked and no pending signal remains.
            marked = _removal_mark(row) is not None
            if marked:
                if not _resolves_reinstalled(plugin, artifact_id):
                    logger.info("setup obligation for a removed plugin left "
                                "as it is (plugin=%s): not resolved as "
                                "reinstalled at this artifact", plugin)
                    return False
                if row.get("status") in ("failed", "stale"):
                    consent_pending = True
            elif row.get("status") == "stale":
                consent_pending = True
            if not consent_pending:
                return True if stale_release else False
            # Either terminal, or RELEASED under a verdict that a newly pending
            # consent has made stale. The released case matters during the
            # dispatch window: the row is still `pending` while `_run_episode`
            # awaits the bus, so a revoke landing there used to hit the
            # early-return above and never re-arm — the settled re-approval then
            # found a `dispatched` row and declined, leaving the RE-MINTED secret
            # unprovisioned while the accepted turn had provisioned the old one.
            # Re-arming mints a new id, so the in-flight dispatch's own
            # `_update_episode` becomes a no-op against the superseded row.
            gen = int(row.get("gen") or 0) + 1
            fresh = _new_row(plugin, artifact_id, gen)
            fresh["created_ts"] = row.get("created_ts") or fresh["created_ts"]
            previous = _previous_failure_for(row)
            if previous is not None:
                fresh["previous_failure"] = previous
            data["episodes"] = [e for e in data["episodes"]
                                if e.get("plugin") != plugin]
            data["episodes"].append(fresh)
            _save(data)
            logger.info("setup obligation re-armed (plugin=%s gen=%d): %s",
                        plugin, gen,
                        "the plugin was reinstalled at the same artifact"
                        if marked else
                        "a consent for this artifact is pending again")
            return True
        # No row, or a row for a superseded artifact.
        data["episodes"] = [e for e in data["episodes"]
                            if isinstance(e, dict)
                            and e.get("plugin") != plugin]
        data["episodes"].append(_new_row(plugin, artifact_id, 0))
        _save(data)
        return True
    except Exception:  # noqa: BLE001 — the reconcile path must never see a raise
        logger.exception("setup obligation ensure failed (plugin=%s)", plugin)
        return False


# ---------------------------------------------------------------------------
# Round ledger
# ---------------------------------------------------------------------------

def open_round(*, plugin: str, artifact_id: str, identities: list[str],
               verdict: bool = True) -> dict[str, str]:
    """SEAL a consent round's membership BEFORE any keyboard posts (impl
    r4): the reconciler declares the COMPLETE per-plugin batch it is about
    to prompt in ONE yield-free call, so a fast Approve on the first
    keyboard can never settle a round that is still registering its other
    members. Returns ``{identity: nonce}`` — the caller threads each nonce
    into that keyboard's decision callbacks (stale-expiry fencing).

    ``identities`` is the COMPLETE current membership for this plugin — the
    caller (``trigger_reconcile.seal_setup_state``) seals nothing unless it
    computed both consent kinds successfully. So merging into an existing
    same-artifact round keeps every DECIDED member (they are this round's
    settlement so far) but PRUNES a still-``open`` member that is no longer
    pending. Without that prune an obsolete member blocks settlement forever:
    unassign a trigger target and reassign to another without changing the
    artifact, and the old target's member stays open (role invalidation does
    not cancel a TriggerConsentKey), so approving the NEW target can never
    settle the round, and the old keyboard's eventual expiry refuses the
    obligation instead — with the new consent acked, nothing re-arms it.

    A different artifact starts a fresh round. SYNCHRONOUS + yield-free —
    cannot interleave with the locked async sections. Never raises (returns {}
    on failure: unfenced but never incorrect).

    ``verdict`` is what makes this round AUTHORITATIVE for setup, and it is the
    MOST RECENT seal that governs (see the assignment below for why sticky was
    wrong). A round serves
    two jobs — it fences the consent keyboards with per-prompt nonces, and it is
    the verdict that releases a setup obligation — and those jobs do not always
    permit the same answer. When the caller cannot establish the plugin's full
    consent position (a non-consent gap hides part of it, the pass spanned
    registry generations, a pending compute failed), the keyboards still need
    their nonces but NO setup conclusion may be drawn. Such a round is sealed
    with ``verdict=False``: settlement consumes it and leaves the obligation
    exactly as it was, holding. One flag, set from one conjunction at the seal
    site, replaces what were three separate call-site conditions — each of which
    was found wrong in a different combination.

    v0.161.0 (#451): ``identities`` may be EMPTY, which seals a POSITIVE
    verdict that this artifact needs no consent — the reconciler's way of
    saying "released" for an ungated plugin, or for one whose consent ack
    survived an update. That is deliberately distinct from the absence of a
    round, which means "no verdict yet" and holds.

    This function does NOT re-arm a terminal obligation — that decision lives in
    :func:`ensure_obligation`, driven by whether a consent is actually pending
    for the artifact. Deriving it here from "did I mint a fresh nonce" was wrong
    in both directions: a promptless pass opened the member, so the later
    prompted pass deduped onto it and minted nothing."""
    try:
        data = _load()
        rnd = data["rounds"].get(plugin)
        if not isinstance(rnd, dict) or rnd.get("artifact_id") != artifact_id:
            rnd = {"artifact_id": artifact_id, "members": {}}
            data["rounds"][plugin] = rnd
        # LAST WRITE WINS, deliberately. The flag answers "could the most recent
        # pass establish this plugin's full consent position?", and settlement
        # reads it at the moment it concludes — so the conclusion always rests on
        # the freshest knowledge. ANDing it across seals instead (the first
        # attempt) STRANDED the obligation: a round downgraded while a gap was
        # open keeps its members, so it does not settle-and-consume until every
        # member is decided, and by then no later pass can restore its authority.
        # A member's approval is an ACK — ground truth about that consent — and
        # stays valid when the unrelated gap that suppressed the verdict clears;
        # what must never happen is CONCLUDING while the position is unknown, and
        # that is exactly what the per-pass predicate prevents.
        rnd["verdict"] = bool(verdict)
        nonces: dict[str, str] = {}
        for identity in identities:
            existing = rnd["members"].get(identity)
            # impl r5 (Terra): a member that is ALREADY open keeps its nonce.
            # A reconcile re-firing a prompt while its keyboard is still live
            # DEDUPES onto that keyboard (coordinator.register_challenge
            # returns created=False, retaining the ORIGINAL finish callback
            # and its nonce) — minting a fresh nonce here would desync the
            # ledger from that retained callback, so the keyboard's eventual
            # deny/expiry would be rejected as stale and the member would
            # never decide. A NEW member, or one being RE-OPENED after a
            # terminal decision (its old keyboard is gone, a fresh keyboard
            # with our new callback+nonce posts), gets a fresh nonce.
            if isinstance(existing, dict) and existing.get("state") == "open" \
                    and existing.get("nonce"):
                nonces[identity] = existing["nonce"]
                continue
            nonce = uuid.uuid4().hex[:8]
            rnd["members"][identity] = {"state": "open", "nonce": nonce}
            nonces[identity] = nonce
        listed = set(identities)
        obsolete = [i for i, m in rnd["members"].items()
                    if i not in listed
                    and isinstance(m, dict) and m.get("state") == "open"]
        for i in obsolete:
            del rnd["members"][i]
        if obsolete:
            logger.info("pruned %d obsolete open member(s) from the setup "
                        "round (plugin=%s): no longer pending", len(obsolete),
                        plugin)
        _save(data)
        return nonces
    except Exception:  # noqa: BLE001 — prompt path must never see a raise
        logger.exception("setup-round open failed (plugin=%s)", plugin)
        return {}


def kick() -> None:
    """Wake the worker (episode created elsewhere, or a reconcile just ran
    and may have made a pending episode's routes live)."""
    if _kick is not None:
        _kick.set()


def open_member_nonce(plugin: str, identity: str) -> str:
    """READ-ONLY: the current OPEN round member's nonce for this consent, or
    ``""`` (no round, round for another artifact's identity set, member
    absent, or member already terminal).

    #494: the on-demand re-prompt path (`consent_reprompt` → each
    reconciler's ``reprompt_pending``) re-posts a keyboard for a consent the
    LAST lifecycle reconcile already sealed. Threading the SEALED member's
    own nonce into that keyboard keeps the stale-decision fence intact — the
    fresh keyboard decides exactly the member the reconciler opened. A
    ``""`` return degrades exactly to today's superseded-keyboard semantics:
    the keyboard can still Approve (approvals are ack-backed ground truth),
    but its deny/expiry decides no member. Mutates nothing; never raises."""
    try:
        data = _load()
        rnd = data["rounds"].get(plugin)
        if not isinstance(rnd, dict):
            return ""
        member = rnd.get("members", {}).get(identity)
        if isinstance(member, dict) and member.get("state") == "open":
            return str(member.get("nonce") or "")
        return ""
    except Exception:  # noqa: BLE001 — a read helper must never raise
        logger.exception("open-member nonce read failed (plugin=%s)", plugin)
        return ""


def _rearm_refused_locked(data: dict, plugin: str, artifact_id: str) -> bool:
    """#494 (design r3/r4): an approval landing AFTER the round that refused
    this artifact's obligation was consumed (expired keyboard → member denied
    → ``status="refused"``; then an on-demand re-prompt's keyboard approves)
    must re-arm the obligation — the refusal note promised "Approving the
    consent will run it", and ``ensure_obligation`` cannot re-arm on its own
    once the ack exists (``consent_pending`` is False from then on).

    Narrow by design: ``refused`` rows only (``failed``/``stale`` keep their
    existing recovery paths), for THIS exact artifact, and only while the
    plugin still RESOLVES in the registry — an approval racing a
    ``plugin_remove`` must not mint a ``pending`` row nothing can ever seal
    or release (a ``pending`` row never decays out of health). An
    unresolvable registry (``resolved_ok=False``) also declines: declining is
    the fail-safe direction, since the next lifecycle reconcile re-arms via
    ``ensure_obligation`` whenever a consent is genuinely pending again.

    Release still requires a fresh AUTHORITATIVE union seal — the approve
    path's reconcile_cb runs one immediately.

    Mutates ``data`` (caller saves). Returns True when it re-armed."""
    row = _row_for(data, plugin, artifact_id)
    if row is None or row.get("status") != "refused":
        return False
    resolved_ok, entry = _resolve_entry(plugin)
    if not resolved_ok or not isinstance(entry, dict):
        logger.info("approve-time re-arm declined (plugin=%s): plugin does "
                    "not resolve", plugin)
        return False
    gen = int(row.get("gen") or 0) + 1
    fresh = _new_row(plugin, artifact_id, gen)
    fresh["created_ts"] = row.get("created_ts") or fresh["created_ts"]
    previous = _previous_failure_for(row)
    if previous is not None:
        fresh["previous_failure"] = previous
    data["episodes"] = [e for e in data["episodes"]
                        if e.get("plugin") != plugin]
    data["episodes"].append(fresh)
    logger.info("setup obligation re-armed on approval (plugin=%s gen=%d): "
                "a refused round's consent was approved", plugin, gen)
    return True


def retire_for_removed(plugin: str) -> None:
    """Durable setup-obligation teardown for a REMOVED plugin: mark its
    obligation row ``stale`` (which decays out of health, unlike ``pending``)
    and drop its round. Closes the approve-racing-removal window (#494 design
    r4, Terra): a re-armed ``pending`` row for a plugin the registry no
    longer resolves can never be sealed or released, so nothing may leave one
    behind.

    #928: a ``failed`` row is NOT converted — it is the only record of why
    setup failed, and ``stale`` would both rewrite that and let it decay — but
    it, and every ``stale`` row, is STAMPED ``removed_ts`` so the reconcile
    sweep can tell a reinstall from a settled installation
    (:func:`ensure_obligation`). Nothing is minted here: a ``pending`` row for
    a plugin that no longer resolves is exactly what #494 forbids, and the
    sweep re-arms only after the plugin resolves again. An already-stamped row
    keeps its stamp (idempotent — a repeated removal is not a newer one).
    ``refused`` rows are left alone: the consent this removal revokes is their
    way back, and the sweep's ``consent_pending`` already re-arms them.
    Best-effort; never raises."""
    try:
        data = _load()
        changed = False
        for e in data["episodes"]:
            if e.get("plugin") != plugin:
                continue
            if e.get("status") in ("pending", "dispatched"):
                e.update({"status": "stale", "updated_ts": _now(),
                          "last_error": "plugin removed"})
                changed = True
            if (e.get("status") in ("failed", "stale")
                    and _removal_mark(e) is None):
                e["removed_ts"] = _now()
                changed = True
        if plugin in data["rounds"]:
            del data["rounds"][plugin]
            changed = True
        if changed:
            _save(data)
            logger.info("setup obligation retired (plugin=%s): plugin "
                        "removed", plugin)
    except Exception:  # noqa: BLE001 — removal teardown must never raise
        logger.exception("setup obligation retire failed (plugin=%s)", plugin)


def rearm_refused_sync(*, plugin: str, artifact_id: str) -> bool:
    """#494 (Sol diff-gate r1): the approve-commit's re-arm, as its own
    yield-free step run BEFORE the ack is persisted. The re-arm and the ack
    live in different files, so their order is the crash contract:

    * crash after re-arm, before the ack — the consent is still pending, so
      the next lifecycle reconcile re-prompts, and the sweep keeps the
      re-armed row `pending` (``consent_pending=True``). Self-healing.
    * crash after the ack (re-arm already durable) — boot's recovery sweep
      approves the member from the persisted ack (or, with the round already
      consumed, the next reconcile seals a fresh authoritative round with the
      consent no longer pending) and the re-armed obligation releases.

    Re-arming AFTER the ack had a window with no exit: ack durable, obligation
    still ``refused``, and ``ensure_obligation`` unable to re-arm because no
    consent is pending anymore.

    Returns True when nothing was required or the required re-arm is durable;
    False ONLY when a REQUIRED re-arm failed to persist (Sol diff-gate r2) —
    the caller must then ABORT the commit before the ack write: proceeding
    would recreate exactly the no-exit window above (ack durable, obligation
    refused, no pending consent left to re-arm through). Never raises."""
    try:
        data = _load()
        if _rearm_refused_locked(data, plugin, artifact_id):
            _save(data)
        return True
    except Exception:  # noqa: BLE001 — commit callback must never see a raise
        logger.exception("pre-ack re-arm failed (plugin=%s)", plugin)
        return False


def record_approval_sync(*, plugin: str, artifact_id: str, identity: str,
                         gen: str) -> None:
    """Record an approval DURABLY in the same yield-free commit step that
    persists the consent ack (impl r3: a crash after the ack but before the
    async finish hook must not strand the round — this write happens
    first; the boot sweep covers a crash even earlier). Approvals are
    ack-backed ground truth, so no nonce check applies. Never raises."""
    try:
        data = _load()
        rnd = data["rounds"].get(plugin)
        if isinstance(rnd, dict) and rnd.get("artifact_id") != artifact_id:
            logger.info("stale approval record ignored (plugin=%s)", plugin)
            return
        if not isinstance(rnd, dict):
            # Synthesized, so NOT authoritative — see on_consent_decision.
            rnd = {"artifact_id": artifact_id, "members": {},
                   "verdict": False}
            data["rounds"][plugin] = rnd
        member = rnd["members"].get(identity) or {}
        member.update({"state": "approved", "gen": gen})
        rnd["members"][identity] = member
        # #494: this same yield-free step re-arms a refused obligation, so a
        # crash between the ack write and the async feed cannot strand the
        # "approved but refused-forever" state.
        _rearm_refused_locked(data, plugin, artifact_id)
        _save(data)
    except Exception:  # noqa: BLE001 — commit callback must never see a raise
        logger.exception("sync approval record failed (plugin=%s)", plugin)


async def on_consent_decision(*, plugin: str, artifact_id: str,
                              identity: str, approved: bool,
                              approval_gen: str = "",
                              nonce: str = "") -> None:
    """Feed ONE terminal consent decision. Approvals re-apply idempotently
    (the sync record already ran) and then settle; denials/expiries apply
    ONLY when ``nonce`` matches the member's current nonce (a superseded
    keyboard's late callback is ignored). Settlement runs under ONE lock
    acquisition; notes/kick happen after release. Never raises."""
    if _lock is None:
        return
    notes: list[tuple[str, str]] = []
    created = False
    try:
        async with _lock:
            data = _load()
            rnd = data["rounds"].get(plugin)
            if isinstance(rnd, dict) and rnd.get("artifact_id") != artifact_id:
                logger.info(
                    "stale consent decision ignored (plugin=%s artifact=%s, "
                    "current round is %s)", plugin, artifact_id,
                    rnd.get("artifact_id"))
                return
            existing_round = isinstance(rnd, dict)
            if not existing_round:
                # Unknown round (store reset, or a round already consumed by an
                # earlier settlement) — synthesize so a live decision is never
                # dropped, but NEVER as authoritative. The reconciler never
                # sealed this round, so nothing established the plugin's consent
                # position for it; concluding from it was the flag's escape
                # hatch, and it let a delayed finish hook RESURRECT a
                # non-authoritative round as an authoritative release.
                rnd = {"artifact_id": artifact_id, "members": {},
                       "verdict": False}
                data["rounds"][plugin] = rnd
            member = rnd["members"].get(identity)
            if not approved and existing_round and member is None:
                # NOT this round's business. The reconciler's sealed membership
                # is authoritative about what the round is waiting on, and it
                # does not list this identity — so a deny/expiry arriving for it
                # comes from a keyboard the reconciler has already stopped
                # counting (its member was pruned as no longer pending, e.g. the
                # trigger's target lost its channel while the keyboard was
                # live). Recording it would add a member the round never had,
                # settle on a denial nobody made about a consent no longer
                # pending, and refuse the obligation with a spurious "you
                # declined" note. The nonce fence cannot catch this: it requires
                # a member to compare against.
                logger.info(
                    "deny/expiry for a non-member ignored (plugin=%s): the "
                    "sealed round does not list this consent", plugin)
                return
            if approved:
                m = member or {}
                m["state"] = "approved"
                # impl r4 (Terra): never overwrite a durably-recorded
                # generation with a blank from a feed whose acks.get failed.
                if approval_gen or not m.get("gen"):
                    m["gen"] = approval_gen
                rnd["members"][identity] = m
                # #494: idempotent mirror of record_approval_sync's re-arm,
                # for a feed whose sync commit step failed (the row is
                # already `pending` after a successful sync step, so this
                # no-ops there).
                _rearm_refused_locked(data, plugin, artifact_id)
            else:
                # Nonce fence (impl r3): a deny/expiry from a SUPERSEDED
                # keyboard (mismatching nonce) must not decide the current
                # prompt. Fencing needs both sides to carry a nonce — a
                # blank on either side degrades to unfenced acceptance.
                cur_nonce = (member or {}).get("nonce") or ""
                if (member is not None and member.get("state") == "open"
                        and nonce and cur_nonce and nonce != cur_nonce):
                    logger.info(
                        "stale deny/expiry ignored (plugin=%s identity "
                        "nonce mismatch)", plugin)
                    _save(data)
                    return
                m = member or {}
                if m.get("state") != "approved":  # an ack outranks an expiry
                    m["state"] = "denied"
                rnd["members"][identity] = m
            created, notes = _settle_locked(data, plugin)
            _save(data)
    except Exception:  # noqa: BLE001 — consent flow must never see a raise
        logger.exception("setup-episode decision handling failed (plugin=%s)",
                         plugin)
        return
    for episode_id, n in notes:
        await _note(n, episode_id=episode_id, status="refused")
    if created and _kick is not None:
        _kick.set()


def _resolve_entry(plugin: str) -> tuple[bool, dict | None]:
    """Three-state registry resolution (impl r7/r8): ``(resolved_ok,
    entry)``. ``resolved_ok=False`` means the registry could not be consulted
    (resolver absent, raised, or returned a non-dict / None) — the caller
    RETAINS state and retries; it must NEVER treat this as a confirmed
    removal. ``(True, {...})`` = a live resolved entry."""
    if _resolve_registry_entry is None:
        return False, None
    try:
        entry = _resolve_registry_entry(plugin)
    except Exception:  # noqa: BLE001
        logger.exception("registry resolve failed (plugin=%s)", plugin)
        return False, None
    if not isinstance(entry, dict):
        return False, None
    return True, entry


def _settle_locked(data: dict,
                   plugin: str) -> tuple[bool, list[tuple[str, str]]]:
    """Settlement body (caller holds the lock / is yield-free): once every
    member is decided the round is CONSUMED and its outcome applied to the
    obligation for the round's artifact —

    * zero members, or all approved ⇒ ``gate="released"`` (the worker may now
      dispatch). A zero-member round is a positive verdict that this artifact
      needs no consent, NOT an empty round to wait on;
    * any denial ⇒ ``status="refused"`` and one operator note. The operator
      declined the endpoint; provisioning it anyway would act against a
      decision they just made. While a consent for that artifact is pending
      again the sweep re-arms the obligation (:func:`ensure_obligation`),
      which is the way back.

    A round with NO obligation belongs to a plugin that declares no
    ``casa.setupTool`` — consume it silently (a denial must emit no spurious
    note). v0.161.0: settlement no longer resolves the registry, so it can no
    longer be deferred; the setup tool is resolved at dispatch instead.

    Returns ``(released, notes)``, each note ``(episode_id, text)`` for the
    row it reports on. Mutates ``data`` (caller saves)."""
    rnd = data["rounds"].get(plugin)
    if not isinstance(rnd, dict):
        return False, []
    members = rnd.get("members") or {}
    # POSITIVE completeness: every member must carry a terminal decision. Waiting
    # only on `state == "open"` inferred a decision by elimination, so a member
    # with an unreadable state (`{}`) counted as approved and released setup for a
    # consent nobody had answered.
    if any(m.get("state") not in ("approved", "denied")
           for m in members.values()):
        return False, []
    artifact_id = rnd.get("artifact_id") or ""
    del data["rounds"][plugin]
    if rnd.get("verdict") is not True:
        # Sealed for keyboard fencing only — the reconciler could not establish
        # this plugin's full consent position in the pass that opened it. The
        # decisions it collected say nothing about setup, so consume the round
        # and leave the obligation untouched: it holds until a pass that CAN
        # establish the position seals an authoritative verdict.
        logger.info("non-authoritative round consumed (plugin=%s): no setup "
                    "conclusion drawn", plugin)
        return False, []
    row = _row_for(data, plugin, artifact_id)
    if row is None or row.get("status") != "pending":
        return False, []
    denied = [i for i, m in members.items() if m.get("state") == "denied"]
    if denied:
        if row.get("gate") == "released":
            # A denial may only withhold a release, never REVOKE one already
            # earned. The nonce fence protects a live member, but it cannot
            # fence a decision whose round is GONE: a late deny/expiry from a
            # superseded keyboard synthesizes a fresh round in
            # `on_consent_decision`, where the member is absent and the fence
            # is skipped by construction. Refusing here would strand the
            # obligation for good — its ack exists, so no re-prompt re-arms it.
            logger.info(
                "late denial ignored (plugin=%s): the obligation for this "
                "artifact was already released by a settled round", plugin)
            return False, []
        row.update({"status": "refused", "updated_ts": _now(),
                    "last_error": f"{len(denied)} unapproved consent(s)"})
        return False, [(row.get("id") or "",
            f"Plugin {plugin}: consent settled with {len(denied)} unapproved "
            "consent(s), so its setup tool was NOT run — it is argument-free "
            "and cannot target a subset. Approving the consent will run it.")]
    if row.get("gate") == "released":
        return False, []
    row.update({
        "gate": "released",
        "approved_identities": sorted(f"{i}#{m.get('gen', '')}"
                                      for i, m in members.items()),
        # #1003: the release instant, so out-of-band evidence can prove the
        # tool ran AFTER the callback secret this settlement minted.
        "released_ts": _now(),
        "updated_ts": _now(),
    })
    # #1003: the composed setup-tool name this row's evidence must carry,
    # captured here (the dispatch captures it again, identically) so the
    # evidence prefilter is a set lookup with no resolver behind it. The
    # artifact is immutable; a plugin that cannot compose one (no setup
    # tool, ambiguous grants) leaves the row outside the prefilter, and the
    # dispatch path owns that case's messaging.
    composed = _expected_setup_tool(plugin)
    if composed:
        row["expected_tool"] = composed
    return True, []


async def _recover_and_settle() -> None:
    """Run on EVERY worker kick (impl r3 + r7): (1) recover rounds stranded
    by a crash between ack persistence and decision recording — any OPEN
    member whose identity has a persisted ack becomes approved with that
    ack's generation; (2) SETTLE every round, which is also how a
    zero-member verdict sealed by the reconciler releases its obligation
    (nothing calls :func:`on_consent_decision` in that case — there is no
    decision to feed). Never raises."""
    if _lock is None:
        return
    notes: list[tuple[str, str]] = []
    created_any = False
    try:
        async with _lock:
            data = _load()
            for plugin in list(data["rounds"].keys()):
                rnd = data["rounds"][plugin]
                if _ack_lookup is not None:
                    for identity, m in (rnd.get("members") or {}).items():
                        if m.get("state") != "open":
                            continue
                        try:
                            gen = _ack_lookup(identity)
                        except Exception:  # noqa: BLE001
                            gen = None
                        if gen is not None:
                            m.update({"state": "approved", "gen": str(gen)})
                # Settle EVERY round, changed or not: covers the crash-window
                # recovery AND a freshly sealed zero-member verdict.
                created, n = _settle_locked(data, plugin)
                created_any = created_any or created
                notes.extend(n)
            _save(data)
    except Exception:  # noqa: BLE001
        logger.exception("setup-round recover/settle sweep failed")
        return
    for episode_id, n in notes:
        await _note(n, episode_id=episode_id, status="refused")
    if created_any and _kick is not None:
        _kick.set()




# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

def start_worker() -> None:
    """Boot seam: start the supervised dispatch worker; it runs the boot
    recovery sweep first, then dispatches ``pending`` episodes."""
    global _worker_task
    if _worker_task is not None and not _worker_task.done():
        return
    _worker_task = asyncio.get_running_loop().create_task(
        _worker(), name="plugin-setup-episodes")
    if _kick is not None:
        _kick.set()


_UNTRACKED_DISPATCH_ERROR = (
    "dispatched before its outcome could be tracked; whether the setup tool "
    "ran is unknown — ask the assistant to have the plugin's setup tool run, "
    "or remove and reinstall the plugin to retry automatically")


async def _retire_untracked_dispatches() -> None:
    """#1010 (diff round 4, Terra S1): a row left ``dispatched`` by a version
    that recorded no outcome key for it — a specialist-courier row from before
    the courier keys existed, or a resident row from before the expected tool
    was captured — can never be settled or reported on: no turn will ever
    write to it. Leaving it is a silent spend (nothing in health, no note);
    re-arming it is an evidence-free re-dispatch that could run a setup tool a
    second time against an external service. So it is RETIRED, visibly: the
    row becomes ``failed`` with a reason that names the manual run, plugin
    health carries it, the operator is told once, and a removal followed by a
    reinstall of the same artifact re-arms it as a fresh attempt
    (INV-PLUG-020). A row that carries either key, or a settlement mark, is
    tracked and is left alone. Never raises; idempotent (a retired row no
    longer matches)."""
    try:
        data = _load()
        retired = []
        for row in data.get("episodes", []):
            if not isinstance(row, dict) or row.get("status") != "dispatched":
                continue
            if row.get("settled_by") or row.get("expected_tool") \
                    or row.get("courier_tool"):
                continue
            row.update({"status": "failed", "updated_ts": _now(),
                        "last_error": _UNTRACKED_DISPATCH_ERROR})
            retired.append(row)
        if not retired:
            return
        _save(data)
        for row in retired:
            logger.warning(
                "setup episode %s retired (plugin=%s): dispatched with no "
                "outcome key, cannot be settled", row.get("id"),
                row.get("plugin"))
            await _note(f"Plugin {row.get('plugin')}: automatic setup was "
                        f"{_UNTRACKED_DISPATCH_ERROR}.",
                        episode_id=row.get("id") or "", status="failed")
    except Exception:  # noqa: BLE001 — a worker pass must not die on this
        logger.exception("untracked-dispatch retirement failed")


async def _worker_pass() -> bool:
    """One drain pass: recover/settle rounds, then dispatch pending episodes.
    Returns True if any episode DEFERRED on transient registry unavailability
    (impl r9, Terra) — the caller schedules a delayed self-kick so recovery
    does not depend on a future reconcile kick that may have coalesced with
    the one that already fired (resolver failure is internal, not tied to a
    reconcile that would kick again).

    #1014: notes owed from an earlier attempt go first — they never make a
    pass ask for a retry (the note pump owns their retry)."""
    await _drain_owed_notes()
    await _recover_and_settle()
    await _retire_untracked_dispatches()
    retry_wanted = False
    for ep in episodes("pending"):
        try:
            if await _run_episode(ep):
                retry_wanted = True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — isolate per episode
            logger.exception("setup episode %s failed unexpectedly",
                             ep.get("id"))
            _update_episode(ep.get("id") or "", status="failed",
                            last_error="internal error (see log)")
    return retry_wanted


def _schedule_retry(delay: float) -> None:
    """Fire ONE delayed self-kick (impl r9). Coalesces: a live retry task is
    not duplicated, so a whole pass of deferred episodes costs one timer."""
    global _retry_task
    if _retry_task is not None and not _retry_task.done():
        return

    async def _later() -> None:
        try:
            await _sleep(delay)
        finally:
            if _kick is not None:
                _kick.set()

    _retry_task = asyncio.get_running_loop().create_task(
        _later(), name="plugin-setup-retry")


async def _worker() -> None:
    while True:
        try:
            assert _kick is not None
            await _kick.wait()
            _kick.clear()
            if await _worker_pass():
                _schedule_retry(_RETRY_INTERVAL_S)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — the worker must survive anything
            logger.exception("plugin-setup worker pass failed")
            await _sleep(5.0)
            if _kick is not None:
                _kick.set()  # self re-kick: never strand pending episodes


def _update_episode(episode_id: str, **fields) -> None:
    data = _load()
    for e in data["episodes"]:
        if e.get("id") == episode_id:
            e.pop("held_for", None)     # stands only while each update says so
            e.update(fields, updated_ts=_now())
            break
    _save(data)


# #803: the applied-routing seam raised. Its OWN object: ``None`` means "no
# registry bound" (the recompute decides) and a tuple is a reading, so a raise
# collapsed into either would fail open or invent a generation.
_ROUTING_UNREADABLE = object()


def _applied_routing_state():
    """One read of the applied-routing seam, fail-closed: ``None`` (seam absent
    or no registry bound), a ``(published, generation)`` tuple, or
    :data:`_ROUTING_UNREADABLE` when the seam raised."""
    if _applied_routing is None:
        return None
    try:
        return _applied_routing()
    except Exception:  # noqa: BLE001
        logger.exception("applied routing read failed")
        return _ROUTING_UNREADABLE


async def _run_episode(ep: dict) -> bool:
    """Dispatch one pending episode. Returns True iff it DEFERRED on
    transient registry unavailability (the caller schedules a delayed
    re-kick); False/None on every terminal or route-gated outcome."""
    plugin = ep["plugin"]
    # #451 INV-PLUG-010: an obligation dispatches ONLY against a POSITIVELY
    # sealed consent verdict for its exact artifact. No verdict yet ⇒ HOLD —
    # never "nothing to wait for, so go". The obligation stays `pending` and
    # actionable in health, and every reconcile kicks a re-check. This is the
    # third answer that mutation-time routing could not express, and the
    # absence of it is what made both #443 attempts fail.
    if ep.get("gate") != "released":
        return
    # impl r8 (Sol+Terra): dispatch-time resolution is THREE-STATE, exactly
    # like settlement — a transient resolver failure must NOT permanently
    # mark a durably-settled episode stale (that would lose the setup after
    # approval). UNAVAILABLE ⇒ keep pending + bounded retry on later kicks;
    # a valid entry with a DIFFERENT artifact ⇒ confirmed supersession
    # (stale); the matching artifact ⇒ proceed.
    resolved_ok, entry = _resolve_entry(plugin)
    if not resolved_ok:
        deferrals = int(ep.get("resolve_deferrals") or 0) + 1
        if deferrals >= _MAX_RESOLVE_DEFERRALS:
            _update_episode(ep["id"], status="stale",
                            last_error="registry unresolvable after retries "
                            "(plugin gone?)")
            await _note(f"Plugin {plugin}: a queued setup run was dropped — "
                        "the plugin could not be resolved. Run its setup tool "
                        "manually if it is still installed.",
                        episode_id=ep["id"], status="stale")
            return
        _update_episode(ep["id"], resolve_deferrals=deferrals,
                        last_error="waiting for registry resolution")
        return True  # deferred — caller schedules a delayed self-kick
    if entry.get("artifact_id") != ep["artifact_id"]:
        # Updated to a NEW artifact (whose own consent round mints its own
        # episode) — this one must never fire (confirmed TOCTOU supersession).
        _update_episode(ep["id"], status="stale",
                        last_error="artifact superseded")
        await _note(f"Plugin {plugin}: a queued setup run was dropped — the "
                    "plugin was updated since the consent. A new consent "
                    "round owns the current version.",
                    episode_id=ep["id"], status="stale")
        return
    # #451: the setup tool is resolved HERE, live from the current manifest —
    # never captured at settlement. That is what makes an update which changes
    # `casa.setupTool` while leaving `casa.callbacks` byte-identical run the
    # NEW tool, without binding the setup contract into a consent identity.
    # The artifact matched above, so a missing declaration means the plugin
    # dropped it under us; say so rather than dispatching a blank tool name.
    tool = entry.get("setup_tool")
    if not tool:
        _update_episode(ep["id"], status="failed",
                        last_error="plugin no longer declares a setup tool")
        return
    # impl r4 (Sol): dispatch only against a LIVE route — the durable
    # approval/settlement happened regardless of the reconcile outcome (a
    # transient reconcile failure must not strand the round), but the setup
    # tool must not point the external service at an unrouted endpoint. The
    # episode stays pending; every reconcile kicks the worker to re-check.
    # #803: read the APPLIED overlays BEFORE the route recomputation. The
    # recompute below verifies durable artifacts — secret sidecars, the marker
    # pair — and reads no overlay, so it answers "live" while a reconcile's
    # unavailable marker has ingress shut (every paired producer kicks this
    # worker from its trigger half before its callback half has swapped, and
    # the four consent-tap reconciles heal one half only). A standing marker
    # DEFERS here without paying the recompute; the capture is compared
    # again, yield-free, before the send, so a publication landing DURING the
    # recompute is seen before the decision. Every refusal these reads produce
    # is a timed deferral (the caller's 5 s self-kick), never a hold: the
    # publication that would clear it may not kick (the revoke sweep kicks
    # only through reconciles that may raise, and a producer that raises
    # before it publishes kicks nothing at all), and a hold with no waker is a
    # lost setup. #825 closed one case of that rather than making the wake
    # dependable: a cancelled callback heal used to clear the marker with no
    # wake, both overlays then reading live so the recovery job stayed idle,
    # and now drains its writes and kicks before the cancellation propagates
    # (INV-CB-010). No registry bound reads ``None``: the recompute decides.
    routing_before = _applied_routing_state()
    if routing_before is _ROUTING_UNREADABLE:
        _update_episode(ep["id"], last_error="applied routing state unreadable")
        return True  # deferred — caller schedules a delayed self-kick
    if routing_before is not None and not routing_before[0]:
        _update_episode(ep["id"],
                        last_error="waiting for plugin routing to be published")
        return True  # deferred — caller schedules a delayed self-kick
    if _routes_live is not None:
        try:
            # #453: OFF THE EVENT LOOP. The gate re-derives both reconcilers'
            # issue sets and now also reads the durable artifacts behind them —
            # the per-trigger secret sidecars, and the callback marker pair
            # under the spool's process-wide lock, which the reconcile holds
            # across fsyncs from a worker thread. The reconcilers put these very
            # reads behind `to_thread` for that reason; this was the one caller
            # that did them inline.
            live = bool(await asyncio.to_thread(_routes_live, plugin))
        except Exception:  # noqa: BLE001
            logger.exception("episode %s: routes_live check failed", ep["id"])
            live = False
        if not live:
            _update_episode(ep["id"],
                            last_error="waiting for live trigger route")
            return
        # ...and RE-ESTABLISH the supersession check the await above broke.
        # Everything from `_resolve_entry` to the dispatch used to be yield-free,
        # which is what made "a superseded artifact must never fire" true rather
        # than likely. Moving this gate off the event loop inserted the first
        # yield into that window — and the awaited work is not short (two
        # registry resolutions plus the secret and marker reads), so a
        # `plugin_update` completing inside it left this episode dispatching the
        # OLD artifact's setup tool against the provider, from a captured
        # `entry`. The resident binding check downstream does not catch it (the
        # published binding still names the old artifact until a reload) and a
        # specialist target has no such check at all.
        resolved_ok, entry = _resolve_entry(plugin)
        if not resolved_ok or entry.get("artifact_id") != ep["artifact_id"]:
            # Deliberately NOT terminal here: re-run the whole ladder from the
            # top on the next kick, where the three-state resolution decides
            # between "unavailable, retry" and "confirmed supersession, stale".
            _update_episode(ep["id"],
                            last_error="artifact changed during the route check")
            return True  # deferred — caller schedules a delayed self-kick
        tool = entry.get("setup_tool")
        if not tool:
            _update_episode(ep["id"], status="failed",
                            last_error="plugin no longer declares a setup tool")
            return
    hold = _load_hold(ep, entry)
    if hold is not None:
        _update_episode(ep["id"], last_error=hold)
        return
    role, instruction = _compose(ep, entry, tool)
    if role is None:
        if _MUTABLE_COMPOSE_FAILURE in instruction:
            # #451 r13 (Sol): having no runnable target is an ASSIGNMENT state,
            # not a property of the artifact — `plugin_assign` repairs it. Making
            # it terminal stranded the obligation for good: with the hand-back
            # gone there is no manual path, and nothing re-arms a terminal row
            # once every consent is acked. So it HOLDS, like the route, secret,
            # binding and dispatch-acceptance gates; assignment reloads kick a
            # re-check. Only an artifact-intrinsic failure stays terminal.
            _update_episode(ep["id"], last_error=f"waiting: {instruction}")
            return
        _update_episode(ep["id"], status="failed", last_error=instruction)
        await _note(f"Plugin {plugin}: automatic setup could not run "
                    f"({instruction}). Run its setup tool manually.",
                    episode_id=ep["id"], status="failed")
        return
    # #1051: a specialist-target episode is sent as a COURIER turn asking
    # `role` (the assistant) to delegate to the specialist, and the delegation
    # ACL refuses that call until the courier's live delegate list declares
    # the specialist. An install makes that true only at its last step (the
    # per-role reload of the resident, #1009), so dispatching earlier spent
    # the whole execution-retry budget inside a window where the courier
    # could not succeed. Hold instead, like the binding gate above: the row
    # stays `pending` and released, and every successful reload — which
    # refreshes that list first — kicks a re-check. Fails CLOSED.
    exec_tier, exec_role = plugin_dispatch.execution_target(entry)
    if exec_tier == "specialist" and _courier_ready is not None:
        try:
            courier_ok = bool(_courier_ready(role, exec_role))
        except Exception:  # noqa: BLE001
            logger.exception("episode %s: courier_ready check failed",
                             ep["id"])
            courier_ok = False
        if not courier_ok:
            _update_episode(ep["id"], held_for="link", last_error=(
                f"waiting for the {role} to be able to delegate to "
                f"'{exec_role}'"))
            return
    ok = False
    attempts = int(ep.get("attempts") or 0)
    while attempts < _MAX_DISPATCH_ATTEMPTS and not ok:
        # #803: the FINAL read, yield-free before the send — inside the loop
        # because the backoff sleep below yields between attempts, and before
        # the attempt counter so a refusal records no attempt that never
        # happened. Everything between the gate's thread and here is
        # synchronous, and ``_setup_dispatch`` reaches its bus enqueue with no
        # further await (pinned by source), so what this read sees is what the
        # bus accepts against. A standing marker, a publication of either
        # kind since the capture (generation), or a read that raised all
        # DEFER on the worker's own timer.
        if _applied_routing is not None:
            now = _applied_routing_state()
            if now is _ROUTING_UNREADABLE:
                reason = "applied routing state unreadable at dispatch"
            elif now is not None and not now[0]:
                reason = "waiting for plugin routing to be published"
            elif now != routing_before:
                reason = "plugin routing was republished during the dispatch check"
            else:
                reason = None
            if reason is not None:
                _update_episode(ep["id"], last_error=reason)
                return True  # deferred — caller schedules a delayed self-kick
        # #1003 (design r2 M5): the worker's `pending` snapshot may predate an
        # evidence settlement that landed during the awaits above — re-read
        # the row immediately before sending; a row that is no longer
        # `pending` (settled by evidence, or otherwise moved on) is not
        # dispatched. A row that is GONE by this id keeps today's designed
        # behaviour (`ensure_obligation`'s re-arm): the in-flight dispatch
        # proceeds and its own write-back becomes a no-op against the
        # superseded row.
        current = _row_by_id(_load(), ep["id"])
        if current is not None and (current.get("status") != "pending"
                                    or current.get("settled_by")):
            return
        attempts += 1
        if _dispatch is not None:
            # #1015: stamp the role this obligation is FOR — the resident
            # that runs the tool, or the specialist a courier turn delegates
            # to — beside the marker. `resolve_grant_identity` yields an
            # identity on a setup-marked origin only to the executing role
            # that equals it, so a delegation to any other role has none.
            _tier, _target = plugin_dispatch.execution_target(entry)
            try:
                ok = await _dispatch(role, instruction, {
                    "synthetic": "plugin_setup",
                    "setup_episode": ep["id"],
                    "plugin_setup_target": _target or "",
                })
            except Exception:  # noqa: BLE001
                logger.exception("episode %s: dispatch raised", ep["id"])
                ok = False
        if not ok and attempts < _MAX_DISPATCH_ATTEMPTS:
            await _sleep(_RETRY_BACKOFF_S[min(attempts - 1,
                                              len(_RETRY_BACKOFF_S) - 1)])
    if ok:
        # Bus accepted — the agent's own reply reports the setup RESULT to
        # the operator (for a specialist target, the resident tells the
        # specialist's answer in its own words); what Casa now also correlates (#521) is whether the
        # dispatched session could run the tool at all. For a RESIDENT
        # execution target the dispatched session itself must carry the
        # namespaced tool, so record it for `report_dispatch_outcome`; a
        # SPECIALIST target's courier session never carries it (the
        # specialist builds options fresh per delegation), so no
        # availability claim can be made about the dispatched session and
        # delivery-only semantics stand there, disclosed.
        # `last_error=""` clears a stale gate-hold message ("waiting for
        # live trigger route") that used to survive into the terminal row.
        # #1010: delivery-only was also a spend-on-failure: a courier whose
        # delegate_to_agent call errored (observed live: the ACL refused it,
        # delegation_not_declared) left the row consumed with no retry and no
        # note. The courier session DOES carry the delegation tool, so that
        # is the tool `report_dispatch_outcome` correlates for a specialist
        # row — under its own key, so the evidence watch never sees it.
        exec_tier, exec_role = plugin_dispatch.execution_target(entry)
        expected_tool = (
            f"{sorted(entry.get('granted_tools') or [])[0]}__{tool}"
            if exec_tier == "resident" else "")
        courier = {}
        if exec_tier == "specialist":
            courier = {"courier_tool": _COURIER_TOOL,
                       "courier_target": exec_role or ""}
        _update_episode(ep["id"], status="dispatched", attempts=attempts,
                        last_error="", expected_tool=expected_tool, **courier)
    else:
        # #451 r4 (Sol): a rejected dispatch HOLDS; it is not terminal. Bus
        # rejection is transient by nature — the commonest cause is that no
        # operator DM is reachable yet (``_setup_dispatch`` returns False when
        # ``operator_identity`` is unavailable), which resolves when Telegram is
        # configured, possibly days later. Marking it ``failed`` made it
        # terminal, and with the hand-back gone there is no second runner to
        # compensate: `ensure_obligation` will not re-arm a terminal row without
        # a pending consent, so an ungated plugin's setup was lost for good. The
        # attempts counter still bounds the retry burst WITHIN a pass; the row
        # stays `pending` and every later kick tries again, visible in health
        # (where `pending` never decays) until it lands.
        _update_episode(ep["id"], attempts=0,
                        last_error="waiting to reach a target agent "
                        f"(last: {attempts} dispatch attempt(s) not accepted)")


def report_dispatch_outcome(episode_id: str, *, tools_used_ok: set,
                            tools_attempted: set,
                            available_tools: "set | None",
                            delegated_ok_targets: "set | None" = None) -> None:
    """#521: correlate a dispatched setup turn's outcome with its episode.

    Called by the executing agent at the END of the turn that carried the
    ``setup_episode`` context marker — on success, on a raising turn, and on
    cancellation alike (the caller reports from a ``finally``). Evidence, in
    precedence order over the row's recorded ``expected_tool``:

    * ran (``tools_used_ok`` — at least one observed non-error result) ⇒ the
      episode stays consumed, marked ``dispatch_outcome="tool_ran"`` (#1183)
      so the status tool stops describing it as running; whatever the turn
      then replies is the agent's own business.
    * anything else ⇒ NOT evidenced: attempted with only error results (a
      listed tool can still be categorically uncallable in the turn — Sol
      design r1: a denied protected tool; an erroring server), tool absent
      from the init list, availability UNKNOWN (``available_tools is None``:
      a warm-reuse session replays no init; a turn that died before one),
      and — #1012 — a tool the init LISTED that the turn never called. That
      last case used to consume the row on a completed turn, on the premise
      that the agent's reply told the operator; but this report runs from
      ``_process``'s ``finally``, before the reply is admitted, suppressed as
      silence or delivered, so it cannot know any reply reached anyone. The
      rule is cut to its one positive fact, as the courier rule was (#1010).
      ``tools_attempted`` and ``available_tools`` are still passed by the
      caller and decide nothing here.

    A non-evidenced turn returns the row to ``pending`` (its released gate is
    kept — the verdict was earned) so the next kick re-dispatches: the
    post-reload kick is the expected healer, exactly the sequence observed
    live (#521: a ``casa_reload`` ran seconds after the toolless turn). Deliberately NO self-kick here — an immediate retry would land in
    the same broken warm session and burn the budget in seconds; the row is
    meanwhile visible in health (``pending`` never decays). Past
    :data:`_MAX_EXECUTION_RETRIES` the obligation fails with an operator
    note (best-effort, scheduled — this function stays synchronous so a
    cancelled turn's ``finally`` can call it).

    #1010: a specialist-target row carries no ``expected_tool`` (the courier
    session never has the specialist's tool) but does carry ``courier_tool``
    and ``courier_target``. Such a row is consumed by exactly one thing: a
    non-error delegation whose canonical target is ``courier_target``
    (``delegated_ok_targets``, role ids), and is then marked
    ``dispatch_outcome="delegated"`` — a delegation, never a claim that the
    specialist's tool ran. A delegation that errored, one to
    some other agent (diff round 3, Astra S1: the intended specialist refused,
    another delegated fine, the courier silent — the row must not be spent),
    or no delegation at all, whether or not the turn completed, returns the
    row to ``pending`` under the same bounded budget, and the exhaustion note
    names the delegation rather than a tool the session never had.

    Rows keyed away by id (superseded by a re-arm or a new artifact), rows
    no longer ``dispatched``, and rows with neither tool name are all no-ops.
    SYNCHRONOUS + yield-free; never raises."""
    try:
        data = _load()
        row = next((e for e in data["episodes"]
                    if e.get("id") == episode_id), None)
        if row is None or row.get("status") != "dispatched":
            return
        if row.get("settled_by"):
            # #1003: an ordinary turn already proved the tool ran (after the
            # release, on this artifact). The dispatched turn's own outcome —
            # typically the older, toolless one finishing late — can neither
            # add to that nor reopen it.
            return
        expected = row.get("expected_tool") or ""
        courier_target = ""
        if not expected:
            expected = row.get("courier_tool") or ""
            courier_target = str(row.get("courier_target") or "")
        if not expected:
            return
        if courier_target:
            # #1010 (diff rounds 1-3, one shape thrice — the courier rule is
            # CUT to its one positive fact, not sharpened again): "listed but
            # uncalled ⇒ consumed" rests on the agent's reply reaching the
            # operator, and this report runs before silence suppression and
            # delivery; tool-name success alone accepted a delegation to
            # ANY agent. A courier row is consumed only by a non-error
            # delegation to its own target; everything else returns it to
            # pending under the bounded budget. #1012 cut the resident rule
            # the same way: only a non-error setup-tool result consumes.
            if courier_target in (delegated_ok_targets or set()):
                row.update({"dispatch_outcome": "delegated",
                            "updated_ts": _now()})
                _save(data)
                return
        elif expected in tools_used_ok:
            row.update({"dispatch_outcome": "tool_ran", "updated_ts": _now()})
            _save(data)
            return
        # #1183: a row this report reopens or fails carries no consuming
        # mark from an earlier report on the same id.
        row.pop("dispatch_outcome", None)
        row.pop("held_for", None)
        retries = int(row.get("execution_retries") or 0) + 1
        plugin = row.get("plugin")
        # What the turn could not do, in the words of the turn that was sent:
        # a resident session runs the setup tool; a courier session delegates
        # it to the specialist.
        could_not = (
            f"delegate the setup tool to '{courier_target}'"
            if courier_target else "run the setup tool")
        if retries >= _MAX_EXECUTION_RETRIES:
            row.update({
                "status": "failed", "execution_retries": retries,
                "updated_ts": _now(),
                "last_error": (f"dispatched turn could not {could_not} "
                               f"({retries} execution attempt(s))"),
            })
            _save(data)
            logger.warning(
                "setup episode %s failed (plugin=%s): no dispatched turn "
                "evidenced %s in %d attempts", episode_id, plugin,
                expected, retries)
            if courier_target:
                note = (f"Plugin {plugin}: automatic setup was dispatched "
                        f"{retries} times but the assistant could not "
                        f"delegate it to '{courier_target}'. Ask the "
                        f"assistant to have '{courier_target}' run the "
                        "plugin's setup tool once it can delegate to it.")
            else:
                note = (f"Plugin {plugin}: automatic setup was dispatched "
                        f"{retries} times but the agent's session could not "
                        "run the setup tool. Run it manually once the "
                        "plugin's tools load.")
            try:
                asyncio.get_running_loop().create_task(
                    _note(note, episode_id=episode_id, status="failed"))
            except RuntimeError:
                pass
            return
        row.update({
            "status": "pending", "attempts": 0,
            "execution_retries": retries, "updated_ts": _now(),
            "last_error": (f"dispatched turn could not {could_not} "
                           f"(execution retry {retries}/"
                           f"{_MAX_EXECUTION_RETRIES}); the next agent "
                           "reload re-dispatches"),
        })
        _save(data)
        logger.info(
            "setup episode %s returned to pending (plugin=%s): dispatched "
            "turn did not evidence %s (retry %d/%d)",
            episode_id, plugin, expected, retries, _MAX_EXECUTION_RETRIES)
    except Exception:  # noqa: BLE001 — the turn path must never see a raise
        logger.exception("setup-episode outcome report failed (id=%s)",
                         episode_id)


def _row_by_id(data: dict, episode_id: str) -> dict | None:
    return next((e for e in data.get("episodes", [])
                 if isinstance(e, dict) and e.get("id") == episode_id), None)


def settle_from_tool_evidence(*, role: str, tool: str, invoked_at,
                              binding, delegated: bool = False) -> bool:
    """#1003: consume a RELEASED obligation on evidence that its setup tool ran
    in an ordinary turn — not the Casa-dispatched one.

    Called by the executing agent the moment a NON-error result for *tool* is
    observed, under its session gate and client lock (so a Casa-dispatched
    setup turn queued behind that turn finds the row settled before it can
    submit its prompt — ``dispatch_still_owed``). Every predicate is positive
    evidence, none fails open:

    * *invoked_at* — the wall-clock instant the ``tool_use`` block was
      observed (a lower bound on execution start) — must be a finite number
      not earlier than the row's ``released_ts``; a row with no finite stamp
      (released before this mechanism existed, or hand-damaged) is never
      settled this way;
    * *binding* — ``{plugin: artifact_id}`` of the AGENT INSTANCE that ran the
      tool (its own resolution, not the registry's current state) — must
      carry the row's exact artifact, and the registry must still resolve the
      plugin to that artifact (not superseded);
    * the plugin's execution target must be ``("resident", role)``, and the
      expected tool name is computed live exactly as the dispatch composes
      it: one granted server namespace, a declared setup tool.

    Only ``pending`` / ``dispatched`` rows with ``gate == "released"`` and no
    prior settlement are candidates; ``dispatched`` stays the one consumed
    status and ``settled_by="turn_evidence"`` is the authoritative mark.

    #1052: a released, unsettled ``failed``/``stale`` row of the current
    installation (:func:`_terminal_candidate`) is a candidate too — its note
    asked the operator to run the setup by hand, and a successful run clears
    it from plugin health. Nothing is in flight for such a row, so the
    session-gate ordering above is not needed, and the executing role may be
    a specialist: the target's ROLE must be *role*, whatever its tier. The
    other proofs are unchanged. *delegated* marks evidence from a delegated
    session (``tools._run_delegated_agent``), which holds no resident session
    gate and so may settle ONLY such a terminal row — a pending specialist row
    belongs to its courier (INV-PLUG-024). Every settlement records
    ``settled_role``. A terminal row released before ``released_ts`` existed
    takes its failure stamp (``updated_ts``) as the lower bound instead.

    Returns True iff a terminal row was cleared: plugin health is a persisted
    report, and the caller regenerates it so the reply that follows the run
    no longer carries the failure. SYNCHRONOUS, yield-free, never raises."""
    cleared = False
    try:
        if not isinstance(tool, str) or not tool:
            return False
        at = _finite(invoked_at)
        if at is None:
            return False
        if not isinstance(binding, dict):
            return False
        # The I/O-free common path (diff rounds 1-2, Astra + Terra S1): this
        # runs inside on_message for EVERY successful plugin-tool result of
        # every ordinary turn, on the loop thread, under the session gate.
        # The watch is a set of composed setup-tool names captured on the
        # rows themselves; membership is the whole prefilter — no store
        # read, no resolver. The store is read only when this process has
        # never read it on the loop (watch unknown) or when the tool IS a
        # watched name — the rare window between a release and its
        # settlement. That rare path stays synchronous on the loop: every
        # other writer of this file is a loop-thread read-modify-write, and
        # a thread-side write would race them. #1052: or when the session's
        # binding carries a plugin with a clearable terminal row.
        watch = _WATCH
        if watch is not None and watch[0] == STORE_PATH \
                and tool not in watch[1] and not watch[2].intersection(binding):
            return False
        data = _load()
        changed = False
        for row in data["episodes"]:
            if not isinstance(row, dict):
                continue
            terminal = _terminal_candidate(row)
            if not terminal:
                if delegated:
                    continue
                if row.get("status") not in ("pending", "dispatched"):
                    continue
                if row.get("gate") != "released" or row.get("settled_by"):
                    continue
            plugin = row.get("plugin")
            artifact = row.get("artifact_id")
            if not isinstance(plugin, str) or not isinstance(artifact, str):
                continue
            released_at = _finite(row.get("released_ts"))
            if released_at is None and terminal:
                released_at = _finite(row.get("updated_ts"))
            if released_at is None or at < released_at:
                continue
            if binding.get(plugin) != artifact:
                continue
            resolved_ok, entry = _resolve_entry(plugin)
            if not resolved_ok or entry.get("artifact_id") != artifact:
                continue
            target = plugin_dispatch.execution_target(entry)
            if terminal:
                if target[0] is None or target[1] != role:
                    continue
            elif target != ("resident", role):
                continue
            setup_tool = entry.get("setup_tool")
            grants = sorted(entry.get("granted_tools") or [])
            if not isinstance(setup_tool, str) or not setup_tool \
                    or len(grants) != 1:
                continue
            expected = f"{grants[0]}__{setup_tool}"
            if tool != expected:
                continue
            was = row.get("status")
            row.update({
                "status": "dispatched", "settled_by": "turn_evidence",
                "settled_ts": _now(), "settled_role": role,
                "expected_tool": expected, "last_error": "",
                "updated_ts": _now(),
            })
            changed = True
            if terminal:
                cleared = True
                logger.info(
                    "setup episode %s cleared by turn evidence (plugin=%s "
                    "role=%s tool=%s): the setup tool ran after the row "
                    "went %s; it leaves plugin health", row.get("id"),
                    plugin, role, expected, was)
            else:
                logger.info(
                    "setup episode %s settled by turn evidence (plugin=%s "
                    "role=%s tool=%s): the setup tool ran in an ordinary "
                    "turn after the release; nothing re-dispatches it",
                    row.get("id"), plugin, role, expected)
        if changed:
            _save(data)
    except Exception:  # noqa: BLE001 — the turn path must never see a raise
        logger.exception("setup-episode evidence settlement failed "
                         "(role=%s tool=%s)", role, tool)
        return False
    return cleared


def _expected_setup_tool(plugin: str) -> str | None:
    """The namespaced setup tool the dispatch would compose for *plugin*
    (exactly `_compose`'s form), or None. Uses the registry resolver — a
    loop-thread call the worker already makes; never from on_message's
    common path."""
    resolved_ok, entry = _resolve_entry(plugin)
    if not resolved_ok or not isinstance(entry, dict):
        return None
    setup_tool = entry.get("setup_tool")
    grants = sorted(entry.get("granted_tools") or [])
    if not isinstance(setup_tool, str) or not setup_tool or len(grants) != 1:
        return None
    return f"{grants[0]}__{setup_tool}"


def dispatch_still_owed(episode_id: str) -> bool:
    """#1003: whether a Casa-dispatched setup turn for *episode_id* should
    still run. ``False`` ONLY for a row that exists and carries a settlement
    mark — a positively settled obligation. A missing row, a ``pending`` or
    ``dispatched`` row without the mark, an empty id and an unreadable store
    all read as owed: the guard suppresses one thing and never races the
    worker's own ``dispatched`` write. Never raises."""
    try:
        if not episode_id:
            return True
        row = _row_by_id(_load(), str(episode_id))
        if row is None:
            return True
        return not bool(row.get("settled_by"))
    except Exception:  # noqa: BLE001
        logger.exception("setup-episode owed check failed (id=%s)", episode_id)
        return True


class _OwedNote:
    """One operator note about one row's transition: the row's id, the
    status the note reports, the text, and the failure classes already
    logged for it (each is logged in full once, then at DEBUG)."""
    __slots__ = ("episode_id", "status", "text", "logged")

    def __init__(self, episode_id: str, status: str, text: str) -> None:
        self.episode_id = episode_id
        self.status = status
        self.text = text
        self.logged: set[str] = set()


def _log_note_failure(entry: _OwedNote, kind: str, level: int,
                      msg: str, *, exc_info: bool) -> None:
    if kind in entry.logged:
        logger.debug("setup-episode operator note still owed (episode=%s, %s)",
                     entry.episode_id, kind)
        return
    entry.logged.add(kind)
    logger.log(level, msg, entry.episode_id, exc_info=exc_info)


async def _send_note(entry: _OwedNote) -> bool:
    """Try *entry* once. True when it is SETTLED — delivered, spent, or there
    is no notifier to deliver to; False only when it is OWED. Never raises
    (a cancellation propagates).

    #1014: owed means ``operator_notify``'s not-ready raise, which happens
    before anything is handed to the transport — the only failure that
    cannot have delivered. Any other failure is a transport error, and a
    transport error can follow a message Telegram accepted (a lost
    acknowledgement), so re-sending it could show the operator the note
    twice: it is logged and spent, as before."""
    if _notify_operator is None:
        return True
    try:
        await _notify_operator(entry.text)
        return True
    except OperatorNotifyBeforeStart:
        # #930: the boot pass runs before the channels start — a designed
        # retry, not a failure.
        _log_note_failure(
            entry, "before_start", logging.INFO,
            "setup-episode operator note owed (episode=%s): the channel has "
            "not started yet; it is sent once it can be", exc_info=False)
        return False
    except RuntimeError:
        _log_note_failure(
            entry, "not_ready", logging.ERROR,
            "setup-episode operator note failed (episode=%s): the channel is "
            "not ready; it is sent once it can be", exc_info=True)
        return False
    except Exception:  # noqa: BLE001
        logger.exception("setup-episode operator note failed (episode=%s); "
                         "not re-sent, it may have been delivered",
                         entry.episode_id)
        return True


def _note_still_true(entry: _OwedNote) -> bool | None:
    """Does the row still stand as *entry* describes it? None when the store
    cannot say (an unreadable or malformed read): the note is kept, neither
    sent nor dropped. A re-arm mints a new row, so the old id is gone."""
    read = _read_store()
    if read.damage in ("unreadable", "malformed"):
        return None
    row = _row_by_id(read.data, entry.episode_id)
    return row is not None and row.get("status") == entry.status


def _owe(entries: "list[_OwedNote]", *, front: bool = False) -> None:
    """The ONLY way an entry enters :data:`_owed_notes`. It also keeps the
    pump alive, synchronously: whenever a note is owed and no drain holds it,
    a pump will retry it."""
    if not entries:
        return
    if front:
        _owed_notes[:0] = entries
    else:
        _owed_notes.extend(entries)
    _ensure_note_pump()


def _ensure_note_pump() -> None:
    global _note_pump_task
    if _note_pump_task is not None and not _note_pump_task.done():
        return
    _note_pump_task = asyncio.get_running_loop().create_task(
        _note_pump(), name="plugin-setup-note-pump")


async def _note_pump() -> None:
    """Retry owed notes, and nothing else: no worker pass, no kick, no
    dispatch. Exists only while a note is owed; it returns, with no await
    between the check and the return, once none is."""
    while _owed_notes:
        try:
            await _note_sleep(_NOTE_RETRY_INTERVAL_S)
            await _drain_owed_notes()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — the pump must outlive anything
            logger.exception("setup-episode note pump pass failed")


async def _drain_owed_notes() -> None:
    """Re-send every owed note once. The list is swapped out synchronously,
    so a note owed meanwhile lands in the emptied list and is not lost; a
    settled note (one :func:`_send_note` settled, or one dropped because its
    row no longer stands as it reports) is never put back, and every
    other one (still owed, or not yet settled when the drain stopped) is, in
    order, even on a cancellation. Never raises (a cancellation
    propagates)."""
    if not _owed_notes:
        return
    batch = _owed_notes[:]
    _owed_notes.clear()
    kept: list[_OwedNote] = []
    i = 0
    try:
        while i < len(batch):
            entry = batch[i]
            still = _note_still_true(entry)
            if still is False:
                logger.info("setup-episode operator note dropped "
                            "(episode=%s): the row no longer stands as it "
                            "reports", entry.episode_id)
            elif still is None or not await _send_note(entry):
                kept.append(entry)
            i += 1
    except Exception:  # noqa: BLE001
        logger.exception("setup-episode owed-note drain failed")
    finally:
        _owe(kept + batch[i:], front=True)


async def _note(text: str, *, episode_id: str, status: str) -> None:
    """Tell the operator about one row's transition to *status*. Sent now
    when the channel can take it; owed and retried when the channel is not
    ready (any other failure is spent, see :func:`_send_note`). Never
    raises (a cancellation propagates)."""
    entry = _OwedNote(episode_id, status, text)
    try:
        still = _note_still_true(entry)
        if still is False:
            logger.info("setup-episode operator note dropped (episode=%s): "
                        "the row no longer stands as it reports", episode_id)
            return
        if still is None or not await _send_note(entry):
            _owe([entry])
    except Exception:  # noqa: BLE001
        logger.exception("setup-episode operator note failed (episode=%s)",
                         episode_id)


def _compose(ep: dict, entry: dict, tool: str) -> tuple[str | None, str]:
    """The fixed Casa-authored setup instruction + execution-target
    selection. Returns ``(role, instruction)`` or ``(None, reason)``.

    Tool binding is UNAMBIGUOUS or nothing: exactly one server-level grant
    is required — zero or several fail the episode (verify blocks such
    plugins upstream with ``setup_tool_ambiguous_server``).

    Target ORDER is the shared ``plugin_dispatch.compose`` (extracted so
    this and ``callback_episodes._compose`` can never drift apart):
    ``resident:assistant`` when targeted; else the lexicographically first
    resident; else the first specialist via assistant delegation.
    Executor-only/empty targets are refused upstream at verify. The
    resident/specialist-delegate INSTRUCTION WORDING differs from
    ``plugin_dispatch.compose``'s generic delegate wrap (it names the exact
    setup tool), so only the resident branches reuse ``compose``'s returned
    instruction verbatim; the specialist branch builds its own text off the
    same decision.
    """
    grants = sorted(entry.get("granted_tools") or [])
    if len(grants) != 1:
        return None, (f"ambiguous or missing MCP server binding "
                      f"({len(grants)} server grants)")
    namespaced = f"{grants[0]}__{tool}"
    targets = entry.get("targets") or []
    residents = sorted(t.split(":", 1)[1] for t in targets
                       if t.startswith("resident:"))
    specialists = sorted(t.split(":", 1)[1] for t in targets
                         if t.startswith("specialist:"))
    # #451: state only what is true of THIS obligation. A released obligation
    # with approved identities followed a consent the operator granted; one
    # released by a zero-member verdict followed no consent at all (an ungated
    # plugin, or an update whose declaration-bound ack survived). Asserting an
    # approval that never happened is the same class of invented fact as #443's
    # "the integration is dead" — see INV-TOOL-005.
    if ep.get("approved_identities"):
        preamble = (f"The operator approved the consent for plugin "
                    f"'{ep['plugin']}' and its secret was (re)minted. ")
    else:
        preamble = (f"Plugin '{ep['plugin']}' was installed or updated and "
                    "declares a setup tool; it needed no new consent. ")
    base = f"[casa plugin setup · episode {ep['id']}] {preamble}"
    # The outcome goes to the operator: its own sentence in one plain line, not a report
    # about a tool ("The setup tool returned: …", casa-test, a Fido upgrade).
    tail = (
        " Call it with no arguments and take no other action; then tell the "
        "operator its outcome in one short plain line, in its own terms, without "
        "naming the tool or saying what it returned."
    )
    resident_text = (
        base + f"Run the setup tool `{namespaced}` now to (re-)point the "
        "external service." + tail)
    role, instruction = plugin_dispatch.compose(entry, resident_text)
    if role is None:
        return None, instruction
    if residents:
        return role, instruction
    sp = specialists[0]
    return "assistant", (
        base + f"Delegate to the specialist '{sp}' with the instruction "
        f"to run its setup tool `{namespaced}` now, with no arguments and no "
        "other action, and to answer with its outcome alone, in one short "
        "plain line, without naming the tool — do not substitute another "
        "agent or tool. Then tell the operator its outcome yourself, in one "
        "short line.")
