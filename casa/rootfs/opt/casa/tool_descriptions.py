"""The real descriptions of protected plugin tools, listed ahead of time.

An approval card is written by a model that is better for knowing what the tool
says about itself: its MCP description and input schema, and the schema is also what
a protected call's argument names are checked against. Those come from the plugin's
own server, listed ahead of time: when a role's plugins are resolved,
:func:`schedule_fill` lists each protected-tool plugin's tools in the background and
keeps the protected ones here, under the artifact id they were listed from, so a
replacement artifact never reads another's entry.

The cache is a small in-memory dict. A miss is normal (not listed yet, a server that
would not list, a plugin with several servers). On a miss the approval path may wait
a little for the listing (:func:`described`): one already in flight, or one that is
due again after a failure. It never starts anything a session build would not, and
never calls a tool. Nothing here ever raises into its caller.
"""

from __future__ import annotations

import asyncio
import logging
import time

logger = logging.getLogger(__name__)

# One listing starts the plugin's server, so a plugin that failed is not started
# again by every session build: it is tried again after this many seconds, and
# given up on after MAX_ATTEMPTS failures in one process.
RETRY_AFTER_S = 300.0
MAX_ATTEMPTS = 3
# How long a protected call waits for its tool's listing before its card goes
# without a checked schema.
WAIT_S = 10.0

_loop: "asyncio.AbstractEventLoop | None" = None
_cache: dict[tuple[str, str], dict] = {}
_listed: set[str] = set()          # artifact ids listed, being listed, or given up on
_attempts: dict[str, int] = {}     # artifact id -> failed listings so far
_failed_at: dict[str, float] = {}  # artifact id -> monotonic time of its last failure
_tasks: set["asyncio.Task"] = set()  # strong references while a fill is in flight
_inflight: dict[str, "asyncio.Task"] = {}  # artifact id -> its listing in flight
_plugins: dict[str, object] = {}     # artifact id -> its resolved plugin, for a due retry


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Name the loop the fills run on: Casa's main loop, once at boot."""
    global _loop
    _loop = loop


def get(artifact_id: str, tool: str) -> "dict | None":
    """``{"description": str | None, "inputSchema": dict | None}`` for the protected
    tool *tool* (its bare name, as the plugin declares it) of that artifact, or None."""
    entry = _cache.get((artifact_id, tool))
    return dict(entry) if entry is not None else None


def plugin_for(artifact_id: str) -> object | None:
    """The resolved plugin whose tools we list for this artifact, if known."""
    return _plugins.get(artifact_id)


def schedule_fill(resolution) -> None:
    """List the protected tools of every plugin in *resolution* in the background.

    Safe from any thread (the protected-tool maps are built on worker threads): the
    work is handed to the bound loop and this never touches the loop itself. A no-op
    before :func:`bind_loop`. Once per artifact id; a failed listing is tried again
    only after ``RETRY_AFTER_S``."""
    loop = _loop
    if loop is None:
        return
    try:
        loop.call_soon_threadsafe(_start, resolution)
    except Exception:  # noqa: BLE001 — a closed loop must not reach a session build
        logger.info("tool descriptions: no fill scheduled, the loop is unavailable")


def _start(resolution) -> None:
    """On the loop: one listing per resolved plugin that declares protected tools and
    has one stdio server to ask."""
    try:
        for rp in getattr(resolution, "plugins", None) or []:
            _start_one(rp)
    except Exception:  # noqa: BLE001 — never into the caller's loop callback
        logger.info("tool descriptions: scheduling failed", exc_info=True)


def _start_one(rp) -> "asyncio.Task | None":
    """Start *rp*'s listing on the running loop when it is due: not listed, not
    being listed, not given up on, and past the cooldown of its last failure."""
    from plugin_continuations import sweep_server
    from plugin_store import StoreError, manifest_protected_tools
    aid = rp.artifact_id
    if aid in _listed:
        return None
    failed = _failed_at.get(aid)
    if failed is not None and time.monotonic() - failed < RETRY_AFTER_S:
        return None
    try:
        names = [e["name"] for e in manifest_protected_tools(rp.manifest)]
    except StoreError:
        return None
    if not names:
        return None
    server = sweep_server(rp)
    if server is None:
        _listed.add(aid)          # settled: not re-read, not logged again
        logger.info("tool descriptions: %s (artifact_id=%s) not listed: it has no "
                    "single stdio server", rp.name, aid)
        return None
    _listed.add(aid)
    _plugins[aid] = rp
    task = asyncio.get_running_loop().create_task(_fill(rp, server, names))
    _tasks.add(task)
    _inflight[aid] = task

    def _done(t: "asyncio.Task") -> None:
        _tasks.discard(t)
        if _inflight.get(aid) is t:
            del _inflight[aid]

    task.add_done_callback(_done)
    return task


async def described(artifact_id: str, tool: str, *,
                    wait_s: "float | None" = None) -> "dict | None":
    """:func:`get`, but on a miss wait up to *wait_s* (default ``WAIT_S``) for this
    artifact's listing in flight, or start one that is due (the same cooldown and
    attempt cap as :func:`schedule_fill`). The listing is shielded: a caller that
    stops waiting leaves it running, so the next call finds it cached. Never raises
    (cancellation of the caller excepted)."""
    entry = get(artifact_id, tool)
    if entry is not None or _loop is None:
        return entry
    try:
        if asyncio.get_running_loop() is not _loop:
            return None
        task = _inflight.get(artifact_id)
        if task is None and artifact_id in _plugins:
            task = _start_one(_plugins[artifact_id])
        if task is None:
            return None
        await asyncio.wait_for(asyncio.shield(task),
                               WAIT_S if wait_s is None else wait_s)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — a listing that is late or failed is a miss
        pass
    return get(artifact_id, tool)


async def _fill(rp, server: dict, names: list[str]) -> None:
    import plugin_continuations
    aid = rp.artifact_id
    try:
        listed = await plugin_continuations.list_plugin_tools(server)
        wanted = set(names)
        found = {t["name"]: t for t in listed if t.get("name") in wanted}
        for name, t in found.items():
            _cache[(aid, name)] = {"description": t.get("description"),
                                   "inputSchema": t.get("inputSchema")}
        _failed_at.pop(aid, None)
        _attempts.pop(aid, None)
    except Exception as exc:  # noqa: BLE001 — a miss, logged; the card goes without
        _failed_at[aid] = time.monotonic()
        _attempts[aid] = _attempts.get(aid, 0) + 1
        final = _attempts[aid] >= MAX_ATTEMPTS
        if not final:
            _listed.discard(aid)          # may be tried again after the cooldown
        logger.info("tool descriptions: listing %s (artifact_id=%s) failed: %s: %s%s",
                    rp.name, aid, type(exc).__name__, exc,
                    f"; giving up after {MAX_ATTEMPTS} attempts" if final else "")


def _reset_for_tests() -> None:
    global _loop
    _loop = None
    _cache.clear()
    _listed.clear()
    _attempts.clear()
    _failed_at.clear()
    _tasks.clear()
    _inflight.clear()
    _plugins.clear()
