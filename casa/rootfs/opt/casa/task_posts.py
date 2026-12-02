"""The posts of every task, filed under the task that made them.

Every message a task posts — its start line, each page of its answer, every
intermediate plugin post (a proposal, a link, a file, a run card) — is filed
under that task, so a reply to any of them finds the task: a delegation's in
the job registry. The index entry exists before the task's first post
(:func:`open`).

The registry keeps the posts on the durable record and rebuilds its indices at
load, keyed by bot, chat and message, so a reply finds its task after a
restart and two bots' equal message ids never meet.
"""
from __future__ import annotations

import collections
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from channels.tg_address import TgAddress

if TYPE_CHECKING:
    from task_model import Requester

logger = logging.getLogger(__name__)

#: How many opened tasks' deliveries are remembered (memory-only).
OPENED_MAX = 512


@dataclass(frozen=True)
class TaskRef:
    """The task that owns a message: its kind and id, its executor, and who
    receives its result."""
    kind: Literal["delegation"]
    task_id: str
    executor: str
    requester: "Requester"


_opened: "collections.OrderedDict[str, TgAddress]" = collections.OrderedDict()


def _job_registry() -> Any:
    """The job registry (delegations) the running Casa holds; ``None`` before
    boot wires it."""
    import tools
    specialists = getattr(tools, "_specialist_registry", None)
    return getattr(specialists, "job_registry", None) if specialists is not None else None


def _row(task_id: str) -> Any:
    """The delegation row of *task_id*, else ``None``."""
    jobs = _job_registry()
    return jobs.get(task_id) if jobs is not None else None


def open(task_id: str, delivery: "TgAddress") -> None:  # noqa: A001 — the index's verb
    """Open the index entry of the task *task_id*, delivered at *delivery*,
    before its first post. The task's record must already be held by its
    registry, so its first post is filed the moment it lands."""
    if not isinstance(delivery, TgAddress):
        raise TypeError("a task's posts need a delivery address")
    if _row(task_id) is None:
        logger.error("task %s opened before its record exists: its posts "
                     "are not filed", str(task_id)[:8])
        return
    _opened[task_id] = delivery
    _opened.move_to_end(task_id)
    while len(_opened) > OPENED_MAX:
        _opened.popitem(last=False)


def delivery_of(task_id: str) -> "TgAddress | None":
    """Where the opened task *task_id* posts, else ``None``."""
    return _opened.get(task_id)


def record(owner: str, addr: "TgAddress") -> None:
    """File the landed message *addr* under the task *owner*: a delegation's
    on its job row. Anything else files nothing. Never raises: filing never
    fails a post."""
    if not isinstance(owner, str) or not owner:
        return
    try:
        if _row(owner) is not None:
            _job_registry().record_task_post(owner, addr)
    except Exception:  # noqa: BLE001 — filing never fails a post
        logger.warning("task post filing failed", exc_info=True)


def _ref(row: Any) -> TaskRef:
    return TaskRef(kind="delegation", task_id=row.id,
                   executor=row.executor or row.specialist_role,
                   requester=row.requester)


def owner(addr: "TgAddress") -> "TaskRef | None":
    """The live task that owns the message *addr*, else ``None``."""
    jobs = _job_registry()
    row = jobs.task_post_owner(addr) if jobs is not None else None
    return _ref(row) if row is not None else None


def ended_owner(addr: "TgAddress") -> "TaskRef | None":
    """The ended task that owned the message *addr*, else ``None``."""
    jobs = _job_registry()
    row = jobs.ended_task_post_owner(addr) if jobs is not None else None
    return _ref(row) if row is not None else None


def executor_of(task_id: str) -> str | None:
    """The agent that runs the task *task_id*, live or ended, else ``None``."""
    row = _row(task_id)
    return _ref(row).executor if row is not None else None


def reset() -> None:
    """Forget the opened deliveries (tests)."""
    _opened.clear()
