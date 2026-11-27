"""A stand-in for the SDK client whose message stream a test feeds, and
builders for the frames a session delivers on it.

The frames are the SDK's own message classes. A builder sets what Casa reads
off a frame (its kind and subtype, a uuid, the task it is about, a parent
tool-use id, what the SDK says it came from, an error mark, a cost total) and
leaves the rest empty.
"""
from __future__ import annotations

import asyncio
from typing import Any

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
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

#: What the SDK says a frame came from: another session's message, and a
#: background task's completion.
PEER = {"kind": "peer"}
COMPLETION = {"kind": "task-notification"}

#: The parent tool-use id on a frame that belongs to a sub-agent.
IN_A_HELPER = "toolu_helper"

SID = "5f0c9a1e-0000-4000-8000-000000000001"

_END = object()
_WAIT_S = 5.0


class StreamClient:
    """The SDK client as a pooled client uses it, with its message stream fed
    by the test. ``feed`` hands frames to the stream, ``end`` closes it (with
    an exception to make it raise), and ``read`` waits until everything fed
    so far has been handled by whoever reads the stream."""

    def __init__(self, options: Any = None, *, writes: asyncio.Queue | None = None) -> None:
        self.options = options
        self.connected = False
        self.disconnects = 0
        self.interrupts = 0
        #: every user line written with ``query``, in order
        self.written: list[dict] = []
        self.interrupted = asyncio.Event()
        #: called (no arguments) each time ``interrupt`` is asked
        self.on_interrupt: Any = None
        self.interrupt_error: Exception | None = None
        self.query_error: Exception | None = None
        #: how often the one-turn read (``receive_response``) was asked for
        self.response_reads = 0
        self.stream_reads = 0
        self._frames: asyncio.Queue = asyncio.Queue()
        #: the uuid of each written line, for ``wrote``; several clients may
        #: share one queue
        self._writes: asyncio.Queue = writes if writes is not None else asyncio.Queue()

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnects += 1

    async def query(self, prompt: Any, session_id: str = "default") -> None:
        if self.query_error is not None:
            raise self.query_error
        if isinstance(prompt, str):
            lines = [{"text": prompt}]
        else:
            lines = [payload async for payload in prompt]
        for line in lines:
            self.written.append(line)
            self._writes.put_nowait(line.get("uuid"))

    async def wrote(self) -> str:
        """The uuid of the next written line not yet asked for."""
        return await asyncio.wait_for(self._writes.get(), _WAIT_S)

    async def interrupt(self) -> None:
        self.interrupts += 1
        self.interrupted.set()
        if self.interrupt_error is not None:
            raise self.interrupt_error
        if self.on_interrupt is not None:
            self.on_interrupt()

    def feed(self, *frames: Any) -> None:
        for frame in frames:
            self._frames.put_nowait(frame)

    def end(self, error: BaseException | None = None) -> None:
        self._frames.put_nowait(error if error is not None else _END)

    async def read(self) -> None:
        """Everything fed so far has been taken and handled by the reader."""
        await asyncio.wait_for(self._frames.join(), _WAIT_S)

    async def receive_messages(self):
        self.stream_reads += 1
        while True:
            item = await self._frames.get()
            try:
                if item is _END:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
            finally:
                # reached when the reader asks for the next frame: the one
                # just yielded has been handled
                self._frames.task_done()

    async def receive_response(self):
        self.response_reads += 1
        raise AssertionError("the one-turn read was asked of a stream that has a reader")
        yield  # pragma: no cover


async def settle(rounds: int = 10) -> None:
    """Let every task that is ready run. For asserting that something did not
    happen: nothing here waits for time to pass."""
    for _ in range(rounds):
        await asyncio.sleep(0)


# --- frames -----------------------------------------------------------------------------------

def init(sid: str = SID) -> SystemMessage:
    return SystemMessage(subtype="init", data={"type": "system", "subtype": "init",
                                               "session_id": sid})


def system(subtype: str) -> SystemMessage:
    return SystemMessage(subtype=subtype, data={})


def user(*, uuid: str | None = None, origin: dict | None = None,
         parent: str | None = None) -> UserMessage:
    return UserMessage(content="", uuid=uuid, parent_tool_use_id=parent, origin=origin)


def echo(uuid: str) -> UserMessage:
    """The stream's replay of a line written with that uuid."""
    return user(uuid=uuid)


def tool_result(*, parent: str | None = None) -> UserMessage:
    return UserMessage(content=[ToolResultBlock(tool_use_id="toolu_call", content="")],
                       parent_tool_use_id=parent)


def text(words: str = "ok", *, parent: str | None = None, error: str | None = None,
         stop_reason: str | None = None) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=words)], model="",
                            parent_tool_use_id=parent, error=error, stop_reason=stop_reason)


def tool_use(name: str = "Read", *, parent: str | None = None) -> AssistantMessage:
    return AssistantMessage(content=[ToolUseBlock(id="toolu_call", name=name, input={})],
                            model="", parent_tool_use_id=parent)


def rate_limit() -> RateLimitEvent:
    return RateLimitEvent(rate_limit_info=RateLimitInfo(status="allowed"),
                          uuid="", session_id="")


def started(task_id: str, task_type: str | None = "local_agent",
            description: str = "a job") -> TaskStartedMessage:
    return TaskStartedMessage(subtype="task_started", data={}, task_id=task_id,
                              description=description, uuid="", session_id="",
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


def result(*, total: float | None = None, origin: dict | None = None,
           is_error: bool = False, num_turns: int = 1, sid: str = SID,
           subtype: str = "success", stop_reason: str | None = "end_turn",
           words: str = "", terminal_reason: str | None = None) -> ResultMessage:
    return ResultMessage(subtype=subtype, duration_ms=0, duration_api_ms=0,
                         is_error=is_error, num_turns=num_turns, session_id=sid,
                         stop_reason=stop_reason, total_cost_usd=total, result=words,
                         terminal_reason=terminal_reason, origin=origin)


def interrupted_result(*, total: float | None = None) -> ResultMessage:
    """The result the SDK ends an interrupted turn with."""
    return result(total=total, is_error=True, subtype="error_during_execution",
                  stop_reason=None, terminal_reason="aborted_streaming")
