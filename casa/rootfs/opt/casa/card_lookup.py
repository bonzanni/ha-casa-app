"""Ask a plugin what a protected call acts on while Casa writes its approval card.

The answer is for display only. Each line describes the record as it was when
the card was written. The approval still covers the call's arguments alone.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from collections.abc import Awaitable, Callable

import plugin_continuations
import plugin_store
import tool_descriptions
from approval_card import CardLine
from text_util import escape_unsafe_text

logger = logging.getLogger(__name__)

LOOKUP_BUDGET_S = 4.0
LINES_MAX = 3
LABEL_MAX = 32
VALUE_MAX = 120

_TASKS: set[asyncio.Task] = set()
_REPORTED: set[str] = set()

_BREAKS = re.compile(r"[\r\n]+")


def _clean(text: str) -> str:
    """One line of plain text, as it will be shown: the text is cut at its line breaks, each
    piece loses the whitespace at its ends, and the pieces that are left are joined by one
    space; spaces inside a piece stay as answered; unsafe characters are spelled out. Linear
    in the text's length, which one pattern matching the whitespace on both sides of a
    break is not."""
    parts = (part.strip() for part in _BREAKS.split(text))
    return escape_unsafe_text(" ".join(part for part in parts if part))


def _rows(text: str) -> "list | None":
    """The answer's ``lines`` list, or ``None`` when the text is not the agreed JSON. The
    whole text must be the JSON object: nothing is extracted from surrounding text."""
    if not isinstance(text, str):
        return None
    try:
        answer = json.loads(text)
    except (ValueError, RecursionError):
        return None
    rows = answer.get("lines") if isinstance(answer, dict) else None
    return rows if isinstance(rows, list) else None


def _lines(rows: list) -> tuple[CardLine, ...]:
    """Keep the first lines that fit after cleaning both fields for display."""
    kept: list[CardLine] = []
    for row in rows:
        if len(kept) == LINES_MAX:
            break
        if not isinstance(row, dict):
            continue
        label, value = row.get("label"), row.get("value")
        if not isinstance(label, str) or not isinstance(value, str):
            continue
        label, value = _clean(label), _clean(value)
        if 1 <= len(label) <= LABEL_MAX and 1 <= len(value) <= VALUE_MAX:
            kept.append(CardLine(label, value))      # never sensitive: no key of the answer marks a line
    return tuple(kept)


def parse_answer(text: str) -> tuple[CardLine, ...]:
    """The lines Casa can show, or an empty tuple for an unreadable answer."""
    rows = _rows(text)
    return _lines(rows) if rows is not None else ()


def _finished(task: asyncio.Task) -> None:
    """Release the call and retrieve any exception, even after the card went ahead."""
    _TASKS.discard(task)
    if not task.cancelled():
        task.exception()


async def lookup(rp, describe_tool: str, tool: str, args: dict) -> tuple[CardLine, ...]:
    """Ask once, with one budget for startup, listing and the answer. The call
    hands over its answer before closing the session and stays tracked through
    teardown. On any failure the card goes ahead without these lines."""
    try:
        server = plugin_continuations.sweep_server(rp)
        if server is None:
            logger.info("card lookup for %s: no single stdio server", rp.name)
            return ()
        handed = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(plugin_continuations.call_plugin_tool(
            server, describe_tool, {"tool": tool, "arguments": args}, handed=handed, reject_error=True))
        _TASKS.add(task)
        task.add_done_callback(_finished)
        try:
            await asyncio.wait({handed, task}, timeout=LOOKUP_BUDGET_S,
                               return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            task.cancel()
            # An error answer may have arrived just as the caller was cancelled.
            if not handed.cancel() and not handed.cancelled():
                handed.exception()
            raise
        if handed.done():
            rows = _rows(handed.result())
            if rows is not None:
                return _lines(rows)
            logger.info("card lookup for %s: answer not readable", rp.name)
        elif task.done():
            if task.cancelled():
                logger.info("card lookup for %s failed: CancelledError", rp.name)
            else:
                task.result()
                raise RuntimeError("no answer handed over")
        else:
            handed.cancel()
            task.cancel()
            logger.info("card lookup for %s: no answer in time", rp.name)
    except plugin_continuations.PluginToolError:
        logger.info("card lookup for %s: error answer", rp.name)
    except Exception as exc:  # noqa: BLE001 — no lookup failure may cost the card
        while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        logger.info("card lookup for %s failed: %s", rp.name, type(exc).__name__)
    return ()


def for_call(artifact_id: str, tool: str, args: dict) -> Callable[[], Awaitable[tuple[CardLine, ...]]] | None:
    """Prepare a lookup for this artifact without starting it. Ignore an invalid
    declaration and report it only once per artifact in this process."""
    rp = None
    try:
        rp = tool_descriptions.plugin_for(artifact_id)
        if rp is None:
            return None
        describe_tool = plugin_store.manifest_describe_tool(rp.manifest)
        if describe_tool is None:
            return None
        return functools.partial(lookup, rp, describe_tool, tool, args)
    except Exception as exc:  # noqa: BLE001 — a card can always go without a lookup
        if artifact_id not in _REPORTED:
            _REPORTED.add(artifact_id)
            logger.info("card lookup for %s (artifact_id=%s): ignoring describe tool (%s)",
                        getattr(rp, "name", None), artifact_id, exc)
        return None


async def drain() -> None:
    """Cancel outstanding calls and wait for their servers to shut down."""
    tasks = list(_TASKS)
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
