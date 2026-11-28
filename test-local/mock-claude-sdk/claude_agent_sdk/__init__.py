"""Deterministic offline shim for claude_agent_sdk.

Records every call to /data/mock_sdk_calls.jsonl (one JSON object per line).
Responds with canned text. Honours the ``resume`` parameter so that
session_id stays stable across a conversation.

Extra knobs (env vars read lazily each call):
- ``MOCK_SDK_LATENCY_SEC``: sleep before returning (for concurrency tests).
- ``MOCK_SDK_REPLY``: override the reply text (default "ok").
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

CALL_LOG = "/data/mock_sdk_calls.jsonl"

# v0.15.1: optional file-driven simulation of an HTTP MCP tool invocation.
# Set MOCK_SDK_TOOL_INVOKE_FILE to a JSON file containing a list of
# {server, tool, args} entries. On each receive_response call the mock
# pops entry 0 and (if options.mcp_servers[server] has a url) makes a
# real JSON-RPC tools/call POST to that URL before yielding messages.
# Used by test-local/e2e/test_ha_delegation.sh to exercise the
# resident-options → SDK → HTTP MCP transport chain without needing a
# live model. See docs/superpowers/plans/2026-04-26-tina-ha-control.md F.1.
TOOL_INVOKE_FILE = "/data/mock_sdk_tool_invoke.json"


def _log(entry: dict[str, Any]) -> None:
    entry = {"ts": time.time(), **entry}
    try:
        with open(CALL_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _post_jsonrpc(url: str, headers: dict[str, str], body: bytes) -> None:
    """Synchronous urllib POST. Called via asyncio.to_thread so the
    surrounding event loop (e.g. an aiohttp test server) isn't blocked."""
    import urllib.request, urllib.error  # stdlib; no new deps in the mock
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()


async def _maybe_invoke_mcp_tool(options: "ClaudeAgentOptions") -> None:
    """If MOCK_SDK_TOOL_INVOKE_FILE points at a non-empty list, pop entry 0
    and POST a JSON-RPC tools/call to that server's HTTP URL. Errors are
    swallowed (and logged) so a misconfigured test can't break unrelated
    code paths."""
    path = os.environ.get("MOCK_SDK_TOOL_INVOKE_FILE", TOOL_INVOKE_FILE)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            entries = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(entries, list) or not entries:
        return

    entry = entries.pop(0)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(entries, fh)
    except OSError:
        pass

    server = entry.get("server")
    tool = entry.get("tool")
    args = entry.get("args") or {}
    cfg = (options.mcp_servers or {}).get(server) or {}
    url = cfg.get("url") if isinstance(cfg, dict) else None
    if not url:
        _log({"event": "mcp_invoke_skipped",
              "server": server, "tool": tool,
              "reason": "no url in options.mcp_servers"})
        return

    headers = cfg.get("headers") or {}
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }).encode("utf-8")

    try:
        await asyncio.to_thread(_post_jsonrpc, url, headers, body)
        _log({"event": "mcp_invoke", "server": server, "tool": tool,
              "url": url, "status": "ok"})
    except Exception as exc:  # noqa: BLE001 — mock must not break callers
        _log({"event": "mcp_invoke", "server": server, "tool": tool,
              "url": url, "status": "error", "exc": str(exc)})


@dataclass
class TextBlock:
    text: str


@dataclass
class ToolUseBlock:
    """Phase 4b — Bug 3 dispatch surface. Real SDK shape: name, input dict,
    optional id used to correlate with a ToolResultBlock."""

    name: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    id: str = ""


@dataclass
class ToolResultBlock:
    """Phase 4b — Bug 3 dispatch surface. Mirrors the real SDK's
    ToolResultBlock fields used by sdk_logging.log_tool_result."""

    tool_use_id: str = ""
    content: Any = None
    is_error: bool | None = None


@dataclass
class AssistantMessage:
    content: list[Any] = field(default_factory=list)


@dataclass
class UserMessage:
    """Phase 4b — Bug 3 dispatch surface. Real SDK shape carries a list of
    ToolResultBlocks when the assistant's tools have run; sdk_logging
    iterates ``content`` looking for ToolResultBlock instances."""

    content: Any = field(default_factory=list)
    # What Casa reads off a user frame of a role's main session
    # (role_tree.TreeState.observe): the defaults say a frame of the main loop
    # that the SDK attributes to nobody. ``uuid`` is the one a written message
    # was stamped with, on the frame that replays it (see
    # ``ClaudeSDKClient.receive_messages``).
    uuid: str | None = None
    parent_tool_use_id: str | None = None
    origin: dict[str, Any] | None = None


@dataclass
class ResultMessage:
    session_id: str
    subtype: str = "result"
    # Optional spec 5.2 §5 usage fields. Default empty so historical
    # E2E scenarios (no MOCK_SDK_USAGE_* env) keep working.
    usage: dict[str, int] = field(default_factory=dict)
    # Phase 4b — sdk_logging.log_turn_done reads num_turns / total_cost_usd.
    num_turns: int = 0
    total_cost_usd: float = 0.0


@dataclass
class SystemMessage:
    subtype: str = "init"
    data: dict[str, Any] = field(default_factory=dict)


# The lifecycle frames of a background task. ``role_tree.py`` imports them at
# module scope, so the mock must export them even though the mock client
# starts no background task and never emits one. Field shapes mirror the real
# SDK's (each a ``SystemMessage`` with the task's own fields beside it).
TERMINAL_TASK_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "stopped", "killed"}
)


@dataclass
class TaskStartedMessage(SystemMessage):
    task_id: str = ""
    description: str = ""
    uuid: str = ""
    session_id: str = ""
    tool_use_id: str | None = None
    task_type: str | None = None


@dataclass
class TaskNotificationMessage(SystemMessage):
    task_id: str = ""
    status: str = ""
    output_file: str = ""
    summary: str = ""
    uuid: str = ""
    session_id: str = ""
    tool_use_id: str | None = None
    usage: dict[str, Any] | None = None


@dataclass
class TaskUpdatedMessage(SystemMessage):
    task_id: str = ""
    patch: dict[str, Any] = field(default_factory=dict)
    status: str | None = None
    session_id: str | None = None
    uuid: str | None = None


@dataclass
class StreamEvent:
    """v0.67.0 voice partial streaming — agent.py imports this at module
    scope, so the mock must export it even though the mock client never
    emits partials (include_partial_messages is accepted and ignored).
    Field shape mirrors the real SDK's message_parser (uuid, session_id,
    event payload dict, parent_tool_use_id)."""

    uuid: str = ""
    session_id: str = ""
    event: dict[str, Any] = field(default_factory=dict)
    parent_tool_use_id: str | None = None


@dataclass
class PermissionResultDeny:
    """v0.68.0 fail-closed in-casa permissions — plugin_grants.py imports
    this at module scope and uses it in the fail_closed can_use_tool callback
    to deny tools not in allowed_tools (residents/specialists have no way to
    answer an interactive prompt). The mock accepts and ignores the return
    value; permission decisions in the offline mock are pre-made by
    ClaudeAgentOptions. Field order and defaults mirror the real SDK:
    PermissionResultDeny(behavior: Literal['deny']='deny', message: str='',
    interrupt: bool=False) — behavior is the discriminant (plain str here;
    the mock avoids importing Literal)."""

    behavior: str = "deny"
    message: str = ""
    interrupt: bool = False


@dataclass
class HookMatcher:
    matcher: str
    hooks: list[Any] = field(default_factory=list)
    # Seconds the matcher's hooks may take. The hook of a role's main sets it
    # (hooks.tree_matcher). The mock runs no hook: accepted and ignored.
    timeout: float | None = None


@dataclass
class AgentDefinition:
    """The definition of a sub-agent a session may start. ``agent.py`` imports
    it at module scope and gives the session of a role's main one definition
    (``ClaudeAgentOptions.agents``). The mock starts no sub-agent: it accepts
    the definition and ignores it. The fields are the ones Casa sets, named
    as the real SDK names them."""

    description: str
    prompt: str
    background: bool | None = None


@dataclass
class ClaudeAgentOptions:
    model: str = ""
    effort: str | None = None
    system_prompt: str = ""
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    permission_mode: str = ""
    max_turns: int = 0
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    hooks: dict[str, Any] = field(default_factory=dict)
    cwd: str | None = None
    resume: str | None = None
    setting_sources: list[str] = field(default_factory=list)
    # (f) v0.69.9: all three option builders set skills="all" (replaces the
    # deprecated bare "Skill" in allowed_tools). Mock accepts + ignores it.
    skills: Any = None
    # Plan 4b (commit 28b8748): casa_core wires plugins=build_sdk_plugins(...)
    # into resident SDK construction. Without this field the dataclass init
    # raised TypeError, every turn failed, and /data/sessions.json stayed
    # empty — masking the bug under unit tests (which use the host's real
    # SDK). See reference_mock_sdk_drift in memory for the v0.5.9 precedent.
    plugins: list[Any] = field(default_factory=list)
    # v0.154.0 (#430): agent._build_options passes
    # env=sanitized_env_for_resolution(...) on EVERY turn, so without this
    # field the dataclass init raised TypeError and every turn failed —
    # the same shape as `plugins` above, and it recurred for the same reason
    # (unit tests use the host's REAL sdk, which has the field). The mock
    # accepts and ignores it: it spawns no subprocess to hand an environment
    # to. This was found four releases late, with the whole e2e tier failing
    # at its first turn.
    env: dict[str, Any] = field(default_factory=dict)
    # Phase 4b — Bug 4 stderr callback field. sdk_logging.with_stderr_callback
    # wraps the options struct via dataclasses.replace(options, stderr=cb);
    # the mock's frozen=False default still requires the field to exist.
    stderr: Any = None
    # v0.67.0 voice partial streaming: agent._build_options passes this for
    # every channel (True only for voice). The mock accepts and ignores it —
    # its client never emits StreamEvents, which the agent handles fine
    # (partials are an optimization, not a contract).
    include_partial_messages: bool = False
    # v0.68.0 fail-closed in-casa permissions: agent._build_options passes
    # a can_use_tool callback for residents/specialists. The mock accepts
    # and ignores it; offline permission decisions are pre-made by options.
    can_use_tool: Any = None
    # v0.84.0 effective CLI pin: every Casa option builder selects the
    # boot-verified absolute executable. The mock accepts and ignores it.
    cli_path: str | None = None
    # v0.332.16 (#1111): every Casa option builder raises the per-line stream
    # limit to claude_runtime.SDK_MAX_BUFFER_SIZE. The mock reads no CLI
    # stream, so it accepts and ignores it.
    max_buffer_size: int | None = None
    # v0.97.0 (Release A) restricted webhook runtime: the untrusted-webhook
    # option builder (build_restricted_webhook_options) sets these to lock the
    # runtime down — tools=[] strips built-ins, strict_mcp_config excludes
    # ambient .mcp.json, settings carries {"disableAllHooks": true}. The mock
    # accepts and ignores them (offline builds assert them directly).
    tools: Any = None
    strict_mcp_config: bool = False
    settings: str | None = None
    # v0.127.0: tools._build_specialist_options passes output_format (plus the
    # matching structured-stderr callback) on EVERY in-casa specialist build.
    # Missing here since it was introduced — found in v0.159.0 by
    # tests/test_mock_sdk_parity.py, the static sweep added for #447, not by
    # any e2e run. FOURTH instance of this drift; see `env` and `plugins`
    # above. The mock accepts and ignores it: it spawns no CLI to format.
    output_format: str | None = None
    # #1168 / #1181: the utility one-shots pass
    # extra_args={"no-session-persistence": None} (and setting_sources=[]),
    # and the delegation runner sets a Casa-chosen session_id through
    # dataclasses.replace. The mock accepts both; its client adopts the
    # chosen id below, as the real CLI does.
    extra_args: dict[str, str | None] = field(default_factory=dict)
    session_id: str | None = None
    # The session of a role's main carries one sub-agent definition
    # (agent.Agent._as_main). The mock accepts and ignores it: its client
    # starts no sub-agent.
    agents: dict[str, Any] | None = None


class ClaudeSDKClient:
    """Async-context-manager mock. Answers every message written to it with a
    fixed reply.

    Two ways to read the answer, as on the real client. ``receive_response``
    is the one-turn read: the reply to the last ``query``, to its result.
    ``receive_messages`` is the read of a whole session, which the client of a
    role's main uses (sdk_client_pool): it never ends by itself, and yields
    one turn per written message, in the order written. A turn there begins
    with an ``init`` frame and replays the written message as a user frame of
    the main loop that carries the message's ``uuid``, which is how its writer
    knows the turn is the one it started; then the reply and a result.
    """

    def __init__(self, options: ClaudeAgentOptions) -> None:
        self.options = options
        self._last_prompt: Any = ""
        # Every message written, for ``receive_messages``: (text, uuid).
        self._written: asyncio.Queue = asyncio.Queue()
        # Set by ``interrupt``: the scripted wait of the turn in flight ends.
        self._stop = asyncio.Event()
        # Set by ``interrupt`` until the stopped turn's result is read or a
        # new message is written: a one-turn read meanwhile only ends that
        # turn, as on the real client.
        self._interrupted = False
        # Reuse session id on resume so registry round-tripping is observable.
        # A caller-chosen session id (--session-id) names the new session.
        self._session_id: str = (options.resume or options.session_id
                                 or f"mock-{uuid.uuid4().hex[:12]}")
        # Public attribute mirroring the real SDK's ClaudeSDKClient.session_id.
        self.session_id: str = self._session_id
        _log({
            "event": "client_init",
            "model": options.model,
            "resume": options.resume,
            "assigned_session_id": self._session_id,
        })

    async def __aenter__(self) -> "ClaudeSDKClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        _log({"event": "client_exit", "session_id": self._session_id})

    async def query(self, prompt: Any, session_id: str = "default") -> None:
        """Write *prompt* into the session: a string, or, as the real client
        also takes it, an async iterable of stream-json user messages (what
        Casa writes a message with when it stamps it with a ``uuid``)."""
        if isinstance(prompt, str):
            written = [(prompt, None)]
        else:
            written = []
            async for message in prompt:
                content = (message.get("message") or {}).get("content", "")
                written.append((content, message.get("uuid")))
        for content, mark in written:
            self._interrupted = False
            self._last_prompt = content
            _log({
                "event": "query",
                "session_id": self._session_id,
                "prompt_len": len(content) if isinstance(content, str) else 0,
            })
            self._written.put_nowait((content, mark))

    async def interrupt(self) -> None:
        """Ask the turn in flight to stop: its scripted wait ends at once and
        the turn ends with its reply and its result. A one-turn read that
        follows with nothing newly written (the turn's own reader was
        cancelled) reads that result alone."""
        _log({"event": "interrupt", "session_id": self._session_id})
        self._interrupted = True
        self._stop.set()

    async def _wait(self, seconds: float) -> None:
        """A scripted wait, which an ``interrupt`` cuts short."""
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _turn(self, replay: "UserMessage | None" = None):
        """The frames of one answered turn; *replay* is the frame that plays
        the written message back, for a read that carries one."""
        self._stop.clear()
        await self._wait(float(os.environ.get("MOCK_SDK_LATENCY_SEC", "0") or "0"))

        # Phase 3.1: finer-grained knob for delegate_to_agent degradation
        # tests — milliseconds, stacks with MOCK_SDK_LATENCY_SEC.
        await self._wait(
            float(os.environ.get("MOCK_SDK_DELAY_MS", "0") or "0") / 1000.0)

        # v0.15.1: optionally simulate an HTTP MCP tool invocation before
        # yielding the canned reply. See _maybe_invoke_mcp_tool above.
        await _maybe_invoke_mcp_tool(self.options)

        reply = os.environ.get("MOCK_SDK_REPLY", "ok")

        yield SystemMessage(subtype="init", data={"session_id": self._session_id})
        if replay is not None:
            yield replay
        yield AssistantMessage(content=[TextBlock(text=reply)])
        self._interrupted = False           # this turn's result is read now
        yield ResultMessage(
            session_id=self._session_id,
            usage={
                "input_tokens": int(os.environ.get("MOCK_SDK_USAGE_INPUT", "0") or "0"),
                "output_tokens": int(os.environ.get("MOCK_SDK_USAGE_OUTPUT", "0") or "0"),
                "cache_read_input_tokens": int(
                    os.environ.get("MOCK_SDK_USAGE_CACHE_READ", "0") or "0"
                ),
                "cache_creation_input_tokens": int(
                    os.environ.get("MOCK_SDK_USAGE_CACHE_WRITE", "0") or "0"
                ),
            },
        )

    async def receive_response(self):
        if self._interrupted:
            # A read after an ``interrupt`` with nothing newly written: the
            # stopped turn ends with its result, and no new turn begins.
            self._interrupted = False
            yield ResultMessage(session_id=self._session_id)
            return
        if not self._written.empty():
            self._written.get_nowait()      # answered here, not by a session read
        async for frame in self._turn():
            yield frame

    async def receive_messages(self):
        while True:
            content, mark = await self._written.get()
            async for frame in self._turn(UserMessage(content=content, uuid=mark)):
                yield frame


class SdkMcpTool:
    """Mock of claude_agent_sdk.SdkMcpTool.

    Real SDK's @tool decorator wraps an async function into a dataclass with
    ``name``, ``description``, ``input_schema``, ``handler`` attributes.
    v0.13.1's mcp_bridge._build_tool_dispatch iterates CASA_TOOLS expecting
    each entry to have ``.name`` and ``.handler`` — without this shim the
    mock dropped the decorator silently and callers got raw function objects.
    """

    def __init__(self, name: str, description: str, input_schema, handler):
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self.handler = handler

    def __call__(self, *args, **kwargs):
        # Some call sites invoke the decorated function directly (SDK path).
        return self.handler(*args, **kwargs)


def tool(name: str, description: str, params: dict[str, Any]) -> Any:
    """Mock decorator for @tool. Wraps the async function into an SdkMcpTool-shaped
    object so duck-typing on ``.name``/``.description``/``.input_schema``/``.handler``
    works across the SDK and HTTP bridge paths."""
    def decorator(func):
        return SdkMcpTool(
            name=name, description=description,
            input_schema=params, handler=func,
        )
    return decorator


def create_sdk_mcp_server(name: str = "", tools: list[Any] | None = None) -> dict[str, Any]:
    """Mock MCP server factory. Returns a minimal config dict."""
    return {
        "type": "stdio",
        "command": "echo",
        "args": ["mock"],
    }


class CLIConnectionError(Exception):
    """Mock of claude_agent_sdk.CLIConnectionError (transport not writable /
    not connected). sdk_logging's loop noise filter matches this EXACT type;
    the mock client never raises it, so the filter is inert offline."""


class ProcessError(Exception):
    """Mock of claude_agent_sdk.ProcessError. Raised when the CLI process fails.

    Matches the real SDK's 3-arg signature so tests that construct it with
    ``ProcessError("msg", exit_code=1)`` or ``exit_code=1, stderr="..."``
    work unchanged.
    """

    def __init__(
        self,
        message: str,
        exit_code: int | None = None,
        stderr: str | None = None,
    ) -> None:
        self.exit_code = exit_code
        self.stderr = stderr
        if exit_code is not None:
            message = f"{message} (exit code: {exit_code})"
        if stderr:
            message = f"{message}\nError output: {stderr}"
        super().__init__(message)


# --- Session API (0.2.x) -------------------------------------------------
# Mirrors the real 0.2.87 session surface (get_session_messages,
# session_sweeper's delete_session). The offline harness has no persisted
# transcript, so they are inert: read returns an empty transcript and delete
# is a recorded no-op.
@dataclass
class SessionMessage:
    """Mock of claude_agent_sdk.SessionMessage: ``.type``
    ('user'|'assistant') and ``.message`` (Any)."""

    type: str = "user"
    message: Any = None
    uuid: str = ""
    session_id: str = ""
    parent_tool_use_id: str | None = None


def get_session_messages(
    session_id: str, directory: str | None = None,
    limit: int | None = None, offset: int = 0,
) -> list["SessionMessage"]:
    """Mock: no persisted transcript offline → empty list (callers handle it)."""
    _log({"event": "get_session_messages",
          "session_id": session_id, "directory": directory})
    return []


def delete_session(session_id: str, directory: str | None = None) -> None:
    """Mock: no real transcript file to delete — record the call and no-op."""
    _log({"event": "delete_session",
          "session_id": session_id, "directory": directory})
    return None


__all__ = [
    "AgentDefinition",
    "AssistantMessage",
    "CLIConnectionError",
    "ClaudeAgentOptions",
    "ClaudeSDKClient",
    "HookMatcher",
    "PermissionResultDeny",
    "ProcessError",
    "ResultMessage",
    "SdkMcpTool",
    "SessionMessage",
    "StreamEvent",
    "SystemMessage",
    "TERMINAL_TASK_STATUSES",
    "TaskNotificationMessage",
    "TaskStartedMessage",
    "TaskUpdatedMessage",
    "TextBlock",
    "ToolResultBlock",
    "ToolUseBlock",
    "UserMessage",
    "tool",
    "create_sdk_mcp_server",
    "delete_session",
    "get_session_messages",
]
