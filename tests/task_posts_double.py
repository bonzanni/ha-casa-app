"""A stand-in for the ``task_posts`` index in the channel's tests.

The channel files every task's landed post through ``task_posts.record`` and
asks ``task_posts.owner`` / ``ended_owner`` who owns a quoted post. The double
answers the way the index does, from the delegations the test opens here.
"""
from __future__ import annotations

from task_model import Requester
from task_posts import TaskRef


class TaskPostsDouble:
    def __init__(self) -> None:
        self.delegations: dict[str, TaskRef] = {}
        self.live: dict = {}            # TgAddress -> TaskRef
        self.ended: dict = {}           # TgAddress -> TaskRef
        self.filed: list = []           # (owner, address), every call

    def delegation(self, task_id: str, executor: str, *,
                   requester: str = "assistant") -> TaskRef:
        ref = TaskRef("delegation", task_id, executor, Requester(requester, {}))
        self.delegations[task_id] = ref
        return ref

    def post(self, task_id: str, addr) -> None:
        self.live[addr] = self.delegations[task_id]

    def end(self, task_id: str) -> None:
        for addr in [a for a, r in self.live.items() if r.task_id == task_id]:
            self.ended[addr] = self.live.pop(addr)

    # -- the index's interface ------------------------------------------
    def owner(self, addr):
        return self.live.get(addr)

    def ended_owner(self, addr):
        return self.ended.get(addr)

    def record(self, owner: str, addr) -> None:
        self.filed.append((owner, addr))
        if owner in self.delegations:
            self.live[addr] = self.delegations[owner]


def install(monkeypatch) -> TaskPostsDouble:
    """Replace the index's three functions with a double."""
    import task_posts
    double = TaskPostsDouble()
    for name in ("owner", "ended_owner", "record"):
        monkeypatch.setattr(task_posts, name, getattr(double, name))
    return double
