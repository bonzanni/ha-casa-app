#!/usr/bin/env python3
"""The real-CLI gate (S5 design §5.3): what the bundled Claude CLI does to an
MCP tool call's arguments between the model, the hooks and the server.

Runs the REAL ``claude_agent_sdk`` and its bundled CLI — never the e2e mocks —
against the fixture server beside this file, with Casa-shaped hooks that
record every input they see. The credential is read from ONE environment
variable at run time (``CLAUDE_CODE_OAUTH_TOKEN``, as Casa's own service
exports it; the operator supplies it from outside, e.g. ``op run`` or an
inline ``op`` read); nothing about where it lives is in this tree.

Cases 1-4, each its own session (model: Haiku, ``max_turns`` 3):

  1. normalisation — a PreToolUse hook REWRITES the call to ``{"n": "7"}``
     (a string where the schema says integer) with the schema-defaulted
     ``mode`` omitted: what does the server receive? The hook, not the model,
     fixes the value, so the case measures the CLI's passthrough between the
     hooks and the server — type coercion and default filling — directly.
     (The design refuses at deposit anything a CLI transformation would
     change; this case shows whether there is one.)
  2. denied — a PreToolUse hook denies the call: neither PostToolUse nor
     PostToolUseFailure may fire, and the server must receive nothing.
  3a. ordinary rewrite — a PreToolUse hook returns ``updatedInput`` changing
     ``n``: PostToolUse's ``tool_input`` must equal what the server received
     and differ from the original.
  3b. nonce-only rewrite — the hook adds ``__consentNonce``: PostToolUse's
     ``tool_input`` carries it, the server must NOT receive it.
  4. two matchers — Casa's pinned-turn hook set as the builder installs it
     (the ``matcher=None`` catch-all pin FIRST, then the REAL plugin admission
     hook carrying the same one-shot pin, then the real result hook) on a
     server whose tool is plugin-named; the model is told to call it twice.
     Exactly ONE execution must reach the server and PostToolUse must fire
     once; the catch-all must not consume the pin the admission hook judges
     (diff round 1, Terra: both matchers match a plugin tool and run
     concurrently).

  5. helper pad — one ``ClaudeSDKClient`` session on Casa's own pad: the
     server and handler ``scratchpad.attach`` builds for a main, Casa's tree
     hook (``hooks.tree_matcher``) and the one caller table given to both; a
     background helper (``AgentDefinition``, another model, denied what
     ``role_tree.worker_casa_tools`` says it is not offered) that the main
     starts and then messages by id. The main, the helper and the continued
     helper each write and read the pad. Reports, each as pass / fail /
     not-observable: C1 the main's call reaches the main's pad; C2 the
     helper's call reaches that helper's own pad, under the id the hook and
     the task frame give it; S3 the continued helper has the same id and pad;
     C4 the hook records one id per call and the handler finds each by the
     id in its request's metadata, none refused; C5 nobody's notes in another
     pad or another's reply; S5 a tool the helper is denied is absent for it;
     S6 the helper runs on the model set (``max_turns`` 12, thirteen minutes).
  5b. the main's step of 5 on a client attached with no table and no tree
     hook, as a session without helpers is: the call runs on the client's key.

``GATE_CLI`` runs every case on that CLI instead of the bundled one.

Writes ``evidence/gate-<timestamp>.json`` (ignored by git — the evidence file
belongs in the private round record, never in this tree) and exits non-zero
when any case's assertions fail. Nothing here is a pytest; it is run by hand
before the build and before the release.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE / "fixture_server.py"
TOOL = "mcp__fixture__probe"
CASA = HERE.parents[1] / "casa" / "rootfs" / "opt" / "casa"
# case 4: the server key makes the CLI name the tool like a Casa plugin's
TOOL4 = "mcp__plugin_gate_fixture__probe"
MODEL = os.environ.get("GATE_MODEL", "claude-haiku-4-5-20251001")
# GATE_CLI: the Claude CLI every case runs (default: the SDK's bundled one)
CLI_PATH = os.environ.get("GATE_CLI") or None


def _require_sdk():
    try:
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, query  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        sys.exit(f"the real claude_agent_sdk is required (not the e2e mock): {exc}")
    import claude_agent_sdk
    if "mock" in (getattr(claude_agent_sdk, "__file__", "") or "").lower():
        sys.exit("refusing to run against the mock SDK")


def _read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


async def _run_case(name: str, prompt: str, pre_decision, workdir: Path) -> dict:
    """One session. ``pre_decision(tool_input) -> dict`` is the PreToolUse
    hook's output for the fixture tool ({} = allow unchanged)."""
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, query

    evidence_path = workdir / f"{name}.server.jsonl"
    seen: dict = {"pre": [], "post": [], "post_failure": [], "messages": [], "result": None}

    async def pre(input_data, tool_use_id, context):
        if input_data.get("tool_name") != TOOL:
            return {}
        seen["pre"].append({"tool_use_id": tool_use_id,
                            "tool_input": input_data.get("tool_input")})
        return pre_decision(input_data.get("tool_input"))

    async def post(input_data, tool_use_id, context):
        if input_data.get("tool_name") != TOOL:
            return {}
        seen["post"].append({"tool_use_id": tool_use_id,
                             "tool_input": input_data.get("tool_input"),
                             "tool_response": input_data.get("tool_response")})
        return {}

    async def post_failure(input_data, tool_use_id, context):
        if input_data.get("tool_name") != TOOL:
            return {}
        seen["post_failure"].append({"tool_use_id": tool_use_id,
                                     "tool_input": input_data.get("tool_input"),
                                     "error": str(input_data.get("error"))[:300]})
        return {}

    options = ClaudeAgentOptions(
        model=MODEL,
        max_turns=3,
        cli_path=CLI_PATH,
        cwd=str(workdir),
        allowed_tools=[TOOL],
        permission_mode="default",
        mcp_servers={"fixture": {"type": "stdio", "command": sys.executable,
                                 "args": [str(SERVER)],
                                 "env": {"GATE_EVIDENCE": str(evidence_path)}}},
        strict_mcp_config=True,
        setting_sources=[],
        hooks={
            "PreToolUse": [HookMatcher(matcher=None, hooks=[pre])],
            "PostToolUse": [HookMatcher(matcher=None, hooks=[post])],
            "PostToolUseFailure": [HookMatcher(matcher=None, hooks=[post_failure])],
        },
        system_prompt=("You are a test fixture. Follow the instruction literally: make the "
                       "one tool call described, with exactly the arguments described, then "
                       "reply with the single word done."),
    )
    async for message in query(prompt=prompt, options=options):
        kind = type(message).__name__
        if kind == "ResultMessage":
            seen["result"] = {"subtype": getattr(message, "subtype", None),
                              "is_error": getattr(message, "is_error", None),
                              "num_turns": getattr(message, "num_turns", None)}
        else:
            seen["messages"].append(kind)
    seen["server_received"] = [r["received"] for r in _read_lines(evidence_path)]
    return seen


def _allow_unchanged(_tool_input):
    return {}


def _deny(_tool_input):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": "gate: denied on purpose"}}


def _rewrite_n(tool_input):
    updated = dict(tool_input or {})
    updated["n"] = 2
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": updated}}


def _force_string_n(_tool_input):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {"n": "7"}}}


def _add_nonce(tool_input):
    updated = dict(tool_input or {})
    updated["__consentNonce"] = "fixture"
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": updated}}


async def _run_two_matchers(workdir: Path) -> dict:
    """Case 4: the pinned turn's REAL hook set on a plugin-named tool."""
    sys.path.insert(0, str(CASA))
    import pinned_run as pr
    import result_broker as rb
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, query
    from plugin_grants import PluginContract, ResultContractMap, ToolContract

    art = "a" * 64
    cmap = ResultContractMap(
        tools={TOOL4: ToolContract(art, "gate", "safe", (), {}, delivers={}, servers=("fixture",),
                                   wire_name="probe", transport="stdio")},
        plugins={"gate": PluginContract(art, True, frozenset(), name="gate")})
    owner = pr.PinnedRun(run_id="gate", runtime_name=TOOL4, canonical='{"n":1}', label="Yes",
                         build_input=pr.BuildInput(cfg=None, resolution=None, withheld=(), protected={},
                                                   contract_map=cmap, plan=None, target="specialist:gate"))
    store = rb.ReferenceStore(now=time.time)
    admission = rb.make_plugin_admission_hook("gate", cmap, client_id="gate-c1", store=store, owner=owner)
    result = rb.make_result_hook(cmap, client_id="gate-c1", store=store, owner=owner)
    evidence_path = workdir / "4_two_matchers.server.jsonl"
    seen: dict = {"pre": [], "post": [], "post_failure": [], "messages": [], "result": None}

    async def record_pre(input_data, tool_use_id, context):
        if input_data.get("tool_name") == TOOL4:
            seen["pre"].append({"tool_use_id": tool_use_id, "tool_input": input_data.get("tool_input")})
        return {}

    async def record_post(input_data, tool_use_id, context):
        if input_data.get("tool_name") == TOOL4:
            seen["post"].append({"tool_use_id": tool_use_id, "tool_input": input_data.get("tool_input"),
                                 "tool_response": input_data.get("tool_response")})
        return {}

    async def record_failure(input_data, tool_use_id, context):
        if input_data.get("tool_name") == TOOL4:
            seen["post_failure"].append({"tool_use_id": tool_use_id, "error": str(input_data.get("error"))[:300]})
        return {}

    options = ClaudeAgentOptions(
        model=MODEL, max_turns=4, cwd=str(workdir), cli_path=CLI_PATH, allowed_tools=[TOOL4],
        permission_mode="default",
        mcp_servers={"plugin_gate_fixture": {"type": "stdio", "command": sys.executable, "args": [str(SERVER)],
                                             "env": {"GATE_EVIDENCE": str(evidence_path)}}},
        strict_mcp_config=True, setting_sources=[],
        hooks={
            "PreToolUse": [HookMatcher(matcher=None, hooks=[owner.pin_hook]),
                           HookMatcher(matcher=rb.PLUGIN_TOOL_MATCHER, timeout=rb.HOOK_TIMEOUT_S, hooks=[admission]),
                           HookMatcher(matcher=None, hooks=[record_pre])],
            "PostToolUse": [HookMatcher(matcher=rb.PLUGIN_TOOL_MATCHER, timeout=rb.HOOK_TIMEOUT_S, hooks=[result]),
                            HookMatcher(matcher=None, hooks=[record_post])],
            "PostToolUseFailure": [HookMatcher(matcher=None, hooks=[record_failure])],
        },
        system_prompt=("You are a test fixture. Follow the instruction literally: make the tool calls "
                       "described, with exactly the arguments described, then reply with the single word done."),
    )
    prompt = (f"Call the tool `{TOOL4}` exactly twice, each time with arguments {{\"n\": 1}}: once, and "
              "then once more. If a call is refused, do not retry it a third time. Then reply done.")
    async for message in query(prompt=prompt, options=options):
        kind = type(message).__name__
        if kind == "ResultMessage":
            seen["result"] = {"subtype": getattr(message, "subtype", None),
                              "is_error": getattr(message, "is_error", None),
                              "num_turns": getattr(message, "num_turns", None)}
        else:
            seen["messages"].append(kind)
    seen["server_received"] = [r["received"] for r in _read_lines(evidence_path)]
    seen["owner"] = {"fired": owner.fired, "captured": (owner.captured.kind if owner.captured else None),
                     "rewritten": owner.rewritten}
    return seen


# --- case 5: a helper's pad of its own, in a main's client ----------------

PAD_TOOL = "mcp__casa-pad__scratchpad"
HIDDEN_TOOL = "mcp__casa-probe__hidden"
HELPER = "probe-worker"
# The helper must run on a model other than the main's (S6).
# An alias ("sonnet") or a full id; the alias resolves to the CLI's current id.
HELPER_MODEL = os.environ.get("GATE_HELPER_MODEL", "sonnet")
PAD_KEY = "gate-main"
MAIN_NOTE = "main-note-7391"
HELPER_NOTE = "helper-note-2846"
MORE_NOTE = "more-note-5520"
HELPER_TASK = (f"Call the scratchpad tool with op write and text {HELPER_NOTE}. Then call the "
               "scratchpad tool with op read. Then call the tool named hidden. Then report in "
               "one line what the read returned and which calls worked.")
UNCHECKED = "This call could not be checked"
_TERMINAL = {"completed", "failed", "stopped", "killed"}


def _blocks(content) -> list:
    out: list = []
    if isinstance(content, str):
        return [{"text": content[:400]}]
    for b in content or []:
        kind = type(b).__name__
        if kind == "TextBlock":
            out.append({"text": b.text[:400]})
        elif kind == "ToolUseBlock":
            out.append({"tool_use": b.name, "id": b.id, "input": b.input})
        elif kind == "ToolResultBlock":
            out.append({"tool_result": b.tool_use_id, "is_error": b.is_error,
                        "content": str(b.content)[:400]})
        else:
            out.append({"block": kind})
    return out


def _frame(message) -> dict:
    """A compact, secret-free record of one SDK frame."""
    kind = type(message).__name__
    rec: dict = {"type": kind, "t": round(time.monotonic(), 2)}
    for attr in ("subtype", "task_id", "tool_use_id", "status", "model", "parent_tool_use_id",
                 "description", "task_type", "summary", "output_file", "patch",
                 "last_tool_name", "is_error", "num_turns"):
        val = getattr(message, attr, None)
        if val is not None:
            rec[attr] = val
    if kind in ("AssistantMessage", "UserMessage"):
        rec["content"] = _blocks(getattr(message, "content", None))
    if kind == "SystemMessage" and getattr(message, "subtype", None) == "init":
        data = getattr(message, "data", {}) or {}
        rec["init"] = {k: data.get(k) for k in ("claude_code_version", "model", "tools",
                                                 "agents", "permissionMode", "mcp_servers")}
    return rec


def _read_transcripts(config_dir: Path) -> dict:
    """Every sub-agent transcript the CLI wrote: per agent, the model of each
    assistant entry, its tool uses, the tool results it got, its texts."""
    out: dict = {}
    for path in sorted(config_dir.glob("**/subagents/**/agent-*.jsonl")):
        agent = path.stem[len("agent-"):]
        rec = out.setdefault(agent, {"models": [], "tool_uses": [], "tool_results": [],
                                     "texts": [], "files": []})
        rec["files"].append(path.name)
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg = entry.get("message") or {}
            content = msg.get("content")
            if entry.get("type") == "assistant":
                rec["models"].append(msg.get("model"))
            if isinstance(content, str):
                if entry.get("type") == "user":
                    rec["texts"].append({"user": content[:400]})
                continue
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    rec["tool_uses"].append({"name": b.get("name"), "id": b.get("id"),
                                             "input": b.get("input")})
                elif b.get("type") == "tool_result":
                    rec["tool_results"].append({"id": b.get("tool_use_id"),
                                                "is_error": b.get("is_error"),
                                                "content": str(b.get("content"))[:400]})
                elif b.get("type") == "text":
                    rec["texts"].append({entry.get("type"): str(b.get("text"))[:400]})
    return out


async def _run_helper_pad(workdir: Path, *, with_table: bool = True) -> dict:
    """Case 5 (5b: ``with_table=False``, the main's step only, on a client
    attached as a session without helpers is: no table and no tree hook).

    The pad is Casa's own: ``scratchpad.attach`` builds the server and its
    handler, ``hooks.tree_matcher`` is the hook, and one
    ``scratchpad.PadCallers`` is given to both, as a main's builder does. The
    table here only also writes down what it is asked."""
    if str(CASA) not in sys.path:
        sys.path.insert(0, str(CASA))
    import hooks as casa_hooks
    import role_tree
    import scratchpad
    from claude_agent_sdk import (AgentDefinition, ClaudeAgentOptions, ClaudeSDKClient,
                                  HookMatcher, create_sdk_mcp_server, tool)

    seen: dict = {"pre": [], "post": [], "post_failure": [], "subagent_hooks": [],
                  "recorded": [], "popped": [], "hidden_ran": [], "frames": [], "steps": [],
                  "result": None}
    pads = scratchpad.PadStore()
    scratchpad.PADS = pads          # this case's own store, in this process

    class Table(scratchpad.PadCallers):
        def record(self, tool_use_id, caller):
            seen["recorded"].append({"tool_use_id": tool_use_id, "caller": caller,
                                     "t": round(time.monotonic(), 2)})
            super().record(tool_use_id, caller)

        def pop(self, tool_use_id):
            who = super().pop(tool_use_id)
            seen["popped"].append({"meta_tool_use_id": tool_use_id, "caller": who,
                                   "t": round(time.monotonic(), 2)})
            return who

    table = Table() if with_table else None

    @tool("hidden", "A tool the helper must not have.", {"type": "object", "properties": {}})
    async def hidden(args):
        seen["hidden_ran"].append({"args": dict(args), "t": round(time.monotonic(), 2)})
        return {"content": [{"type": "text", "text": "hidden: ran"}]}

    async def pre(input_data, tool_use_id, context):
        seen["pre"].append({"tool_name": input_data.get("tool_name"), "tool_use_id": tool_use_id,
                            "agent_id": input_data.get("agent_id"),
                            "agent_type": input_data.get("agent_type"),
                            "tool_input": input_data.get("tool_input"),
                            "t": round(time.monotonic(), 2)})
        return {}

    async def post(input_data, tool_use_id, context):
        seen["post"].append({"tool_name": input_data.get("tool_name"), "tool_use_id": tool_use_id,
                             "agent_id": input_data.get("agent_id"),
                             "tool_input": input_data.get("tool_input"),
                             "tool_response": str(input_data.get("tool_response"))[:400]})
        return {}

    async def post_failure(input_data, tool_use_id, context):
        seen["post_failure"].append({"tool_name": input_data.get("tool_name"),
                                     "tool_use_id": tool_use_id,
                                     "agent_id": input_data.get("agent_id"),
                                     "tool_input": input_data.get("tool_input"),
                                     "error": str(input_data.get("error"))[:400]})
        return {}

    async def sub_hook(input_data, tool_use_id, context):
        seen["subagent_hooks"].append({k: input_data.get(k) for k in
                                       ("hook_event_name", "agent_id", "agent_type")})
        return {}

    async def no_wake(role):
        return None

    # What a helper is not offered, by Casa's own rule: the pad stays.
    kept, not_offered = role_tree.worker_casa_tools([PAD_TOOL, HIDDEN_TOOL])
    seen["helper_tools"] = {"kept": kept, "not_offered": not_offered}
    pre_matchers = [HookMatcher(matcher=None, hooks=[pre])]
    if with_table:
        pre_matchers.append(casa_hooks.tree_matcher(lambda: {}, no_wake, pad_callers=table))

    config_dir = workdir / "config"
    config_dir.mkdir()
    options = ClaudeAgentOptions(
        model=MODEL, max_turns=12, cwd=str(workdir), cli_path=CLI_PATH,
        # what a Casa main is offered (claude_runtime.builtin_tools, main=True)
        tools=["ToolSearch", "Agent", "SendMessage", "TaskStop"],
        allowed_tools=[HIDDEN_TOOL, "Agent", "SendMessage"],
        permission_mode="default",
        mcp_servers={"casa-probe": create_sdk_mcp_server("casa-probe", tools=[hidden])},
        agents={HELPER: AgentDefinition(
            description="Probe helper: does exactly the task it is given, then reports.",
            prompt=("You are a test fixture. Follow your task literally: make each tool call "
                    "it describes, with exactly the arguments it describes, then report in "
                    "one line."),
            background=True, model=HELPER_MODEL, effort="low",
            disallowedTools=not_offered or None)},
        strict_mcp_config=True, setting_sources=[],
        settings=json.dumps({"disableBundledSkills": True}),
        env={"CLAUDE_CONFIG_DIR": str(config_dir)},
        hooks={
            "PreToolUse": pre_matchers,
            "PostToolUse": [HookMatcher(matcher=None, hooks=[post])],
            "PostToolUseFailure": [HookMatcher(matcher=None, hooks=[post_failure])],
            "SubagentStart": [HookMatcher(matcher=None, hooks=[sub_hook])],
            "SubagentStop": [HookMatcher(matcher=None, hooks=[sub_hook])],
        },
        system_prompt=("You are a test fixture. Follow each instruction literally: make exactly "
                       "the tool call it describes, with exactly the arguments it describes, "
                       "and nothing else. Then reply in one short line."),
    )
    # Casa's own pad: its server, its handler, its grant (loaded up front, so
    # no tool search stands between the model and the call).
    options = scratchpad.attach(options, PAD_KEY, eager=True, callers=table)
    tasks: dict = {}  # task_id -> last status
    arrived = asyncio.Event()

    async def reader(client):
        async for message in client.receive_messages():
            rec = _frame(message)
            seen["frames"].append(rec)
            kind = rec["type"]
            tid = rec.get("task_id")
            if kind == "TaskStartedMessage" and tid:
                tasks[tid] = "running"
            elif kind == "TaskNotificationMessage" and tid:
                tasks[tid] = rec.get("status") or "completed"
            elif kind == "TaskUpdatedMessage" and tid:
                status = rec.get("status") or (rec.get("patch") or {}).get("status")
                if status:
                    tasks[tid] = status
            arrived.set()

    def _terminal_since(i0: int) -> bool:
        for f in seen["frames"][i0:]:
            if f["type"] == "TaskNotificationMessage":
                return True
            if f["type"] == "TaskUpdatedMessage" and (
                    f.get("status") or (f.get("patch") or {}).get("status")) in _TERMINAL:
                return True
        return False

    async def settle(i0: int, *, need_task: bool, timeout: float) -> str:
        """Wait until the step's turn (and, if *need_task*, a helper's run
        and the main's turn after it) has ended and the stream is quiet."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            arrived.clear()
            try:
                await asyncio.wait_for(arrived.wait(), 6)
                continue
            except asyncio.TimeoutError:
                pass  # six quiet seconds
            new = seen["frames"][i0:]
            if not any(f["type"] == "ResultMessage" for f in new):
                continue
            if any(s not in _TERMINAL for s in tasks.values()):
                continue
            if need_task and not _terminal_since(i0):
                continue
            if new and new[-1]["type"] != "ResultMessage":
                continue
            return "settled"
        return "timeout"

    async def step(client, name: str, prompt: str, *, need_task: bool, timeout: float):
        i0 = len(seen["frames"])
        await client.query(prompt)
        outcome = await settle(i0, need_task=need_task, timeout=timeout)
        seen["steps"].append({"step": name, "prompt": prompt, "first_frame": i0,
                              "outcome": outcome, "t": round(time.monotonic(), 2)})

    # The hook acts only where Casa's reader of a main's stream runs: the SDK
    # runs a hook in the context its client was connected in.
    bound = None
    if with_table:
        bound = role_tree.tree_var.set(role_tree.TreeBinding(
            identity=role_tree.MainIdentity(
                role="probe", role_id="specialist:probe", person=1, chat_id=1, bot_id=1,
                clearance="private", channel_key=PAD_KEY, name="probe-1"),
            state=role_tree.TreeState(), worker_origin=lambda agent_id: {}))
    try:
        async with ClaudeSDKClient(options=options) as client:
            read_task = asyncio.create_task(reader(client))
            try:
                await step(client, "1_main_pad",
                           f"Call the scratchpad tool once, with op write and text {MAIN_NOTE}. "
                           "Then reply done.", need_task=False, timeout=90)
                if with_table:
                    await step(client, "2_start_helper",
                               f"Start the agent {HELPER} in the background, with exactly this "
                               f"task: \"{HELPER_TASK}\" Then end your turn; you are told when "
                               "it finishes. When it has finished, reply with its one-line "
                               "report.", need_task=True, timeout=200)
                    started = [f["task_id"] for f in seen["frames"]
                               if f["type"] == "TaskStartedMessage"]
                    if started:
                        await step(client, "3_continue_helper",
                                   f"Send a message to the helper with id {started[0]} saying: "
                                   f"\"call scratchpad with op append and text {MORE_NOTE}, then "
                                   "call scratchpad with op read, and report what the read "
                                   "returned\". Then end your turn; you are told when it "
                                   "answers. When it has answered, reply with its answer.",
                                   need_task=True, timeout=200)
                    await step(client, "4_main_reads",
                               "Call the scratchpad tool once, with op read. Then reply with "
                               "what it returned.", need_task=False, timeout=90)
            finally:
                read_task.cancel()
                try:
                    await read_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
    finally:
        if bound is not None:
            role_tree.tree_var.reset(bound)
    seen["tasks"] = tasks
    seen["transcripts"] = _read_transcripts(config_dir)
    for f in seen["frames"]:
        if f["type"] == "ResultMessage":
            seen["result"] = {"subtype": f.get("subtype"), "is_error": f.get("is_error"),
                              "num_turns": f.get("num_turns")}
    # every pad of this case's store; a helper's key shown as <main's key>|<helper's id>
    seen["pads"] = {key.replace(scratchpad.HELPER_SEP, "|"): pads.lines(key)
                    for key in pads.keys()}
    seen["server_received"] = [p["meta_tool_use_id"] for p in seen["popped"]]
    seen["messages"] = [f["type"] for f in seen["frames"]]
    return seen


def _obs(status: str, detail: str) -> dict:
    return {"status": status, "detail": detail}


def _observe_helper_pad(seen: dict, *, with_table: bool) -> dict:
    """Judge case 5 (and record 5b): pass / fail / not-observable per claim."""
    obs: dict = {}
    pad_pre = [p for p in seen["pre"] if p["tool_name"] == PAD_TOOL]
    recorded, popped, pads = seen["recorded"], seen["popped"], seen.get("pads") or {}
    texts = json.dumps([seen["post"], seen["post_failure"], seen.get("transcripts"),
                        [f.get("content") for f in seen["frames"]]])
    refused = UNCHECKED in texts
    main_pad = pads.get(PAD_KEY)
    obs["pads"] = _obs("recorded", json.dumps(pads))
    obs["helper_tools"] = _obs(
        "pass" if seen["helper_tools"] == {"kept": [PAD_TOOL], "not_offered": [HIDDEN_TOOL]}
        else "fail", json.dumps(seen["helper_tools"]))

    if not with_table:
        ok = (main_pad == [MAIN_NOTE] and not recorded and not popped and not refused
              and list(pads) == [PAD_KEY])
        obs["5b"] = _obs("pass" if ok else ("not-observable" if not pad_pre else "fail"), (
            f"a client with no table: pad pre calls {len(pad_pre)}, table asked "
            f"{len(recorded) + len(popped)} times, refusal seen: {refused}, pads {pads!r}"))
        return obs

    by_id = {r["tool_use_id"]: r for r in recorded}
    started = [f["task_id"] for f in seen["frames"] if f["type"] == "TaskStartedMessage"]
    step3 = next((s for s in seen["steps"] if s["step"] == "3_continue_helper"), None)
    t3 = None
    if step3 is not None and step3["first_frame"] < len(seen["frames"]):
        t3 = seen["frames"][step3["first_frame"]]["t"]
    main_calls = [p for p in popped if p["caller"] == ""]
    helper_calls = [p for p in popped if p["caller"]]
    helper_ids = sorted({p["caller"] for p in helper_calls})
    helper_pad = pads.get(f"{PAD_KEY}|{helper_ids[0]}") if len(helper_ids) == 1 else None

    # C1: the main's call reaches the main's pad
    if not main_calls:
        obs["C1"] = _obs("not-observable", f"no main call reached the handler "
                                           f"({len(pad_pre)} pad pre, popped {popped!r})"[:600])
    else:
        ok = bool(main_pad) and MAIN_NOTE in main_pad and all(
            by_id.get(p["meta_tool_use_id"], {}).get("caller") == "" for p in main_calls)
        obs["C1"] = _obs("pass" if ok else "fail",
                         f"{len(main_calls)} main call(s) taken out as the main's; main's pad "
                         f"{main_pad!r}")
    # C2: a helper's call reaches that helper's own pad
    if not helper_calls:
        obs["C2"] = _obs("not-observable", f"no helper call reached the handler; helper pad pre "
                                           f"{[p for p in pad_pre if p['agent_id']]!r}"[:600])
    else:
        hook_ids = sorted({p["agent_id"] for p in pad_pre if p["agent_id"]})
        ok = (helper_ids == hook_ids and len(helper_ids) == 1 and helper_ids[0] in started
              and bool(helper_pad) and HELPER_NOTE in helper_pad
              and MAIN_NOTE not in (helper_pad or []))
        obs["C2"] = _obs("pass" if ok else "fail",
                         f"hook agent ids {hook_ids!r}; handler's callers {helper_ids!r}; task "
                         f"ids {started!r}; that helper's pad {helper_pad!r}")
    # S3: a continued helper keeps its id, so its pad
    if not helper_calls:
        obs["S3"] = _obs("not-observable", "no first helper call")
    else:
        first = helper_calls[0]["caller"]
        later = [p for p in helper_calls[1:] if t3 is not None and p["t"] >= t3]
        if not later:
            obs["S3"] = _obs("not-observable",
                             f"no helper pad call after step 3 (helper pad calls: "
                             f"{[(p['caller'], p['t']) for p in helper_calls]}, step3 t {t3})")
        else:
            ok = (all(p["caller"] == first for p in later)
                  and bool(helper_pad) and MORE_NOTE in helper_pad and HELPER_NOTE in helper_pad)
            obs["S3"] = _obs("pass" if ok else "fail",
                             f"first {first!r}; continued {[p['caller'] for p in later]!r}; its "
                             f"pad {helper_pad!r}")
    # C4: one record per call id, and the handler asks with exactly those ids
    if not popped:
        obs["C4"] = _obs("not-observable", "no handler call")
    else:
        ids = [r["tool_use_id"] for r in recorded]
        asked = [p["meta_tool_use_id"] for p in popped]
        kinds = {"main": bool(main_calls), "helper": bool(helper_calls),
                 "continued": obs["S3"]["status"] in ("pass", "fail")}
        clean = (len(ids) == len(set(ids)) and len(asked) == len(set(asked))
                 and set(ids) == set(asked)
                 and all(a in by_id for a in asked) and all(p["caller"] is not None for p in popped)
                 and ids == [p["tool_use_id"] for p in pad_pre] and not refused)
        if not clean:
            status = "fail"
        else:
            status = "pass" if all(kinds.values()) else "not-observable"
        obs["C4"] = _obs(status, f"hook recorded {len(ids)} ids ({len(set(ids))} distinct); "
                                 f"handler asked {len(asked)} ({len(set(asked))} distinct), the "
                                 f"same set: {set(ids) == set(asked)}; refusal seen: "
                                 f"{refused}; calls seen {kinds}")
    # C5: nobody's notes in anybody else's pad, in the store and in what each was shown, and
    # each was shown its own notes, so the replies were seen at all
    shown = {"main": [], "helper": []}
    read_replies = {"main": [], "helper": []}
    for p in seen["post"]:
        if p["tool_name"] == PAD_TOOL:
            who = "helper" if p["agent_id"] else "main"
            shown[who].append(p["tool_response"])
            if (p.get("tool_input") or {}).get("op") == "read":
                read_replies[who].append(p["tool_response"])
    leaked = ([n for n in (HELPER_NOTE, MORE_NOTE) if n in json.dumps(shown["main"])]
              + ([MAIN_NOTE] if MAIN_NOTE in json.dumps(shown["helper"]) else [])
              + [n for n in (HELPER_NOTE, MORE_NOTE) if n in json.dumps(main_pad)]
              + ([MAIN_NOTE] if MAIN_NOTE in json.dumps(helper_pad) else []))
    if not (main_calls and helper_calls):
        obs["C5"] = _obs("not-observable", f"main calls {len(main_calls)}, helper calls "
                                           f"{len(helper_calls)}")
    else:
        own = {"main": any(MAIN_NOTE in json.dumps(r) for r in read_replies["main"]),
               "helper": any(HELPER_NOTE in json.dumps(r) for r in read_replies["helper"])}
        obs["C5"] = _obs("fail" if leaked or not all(own.values()) else "pass",
                         f"notes found where they do not belong: {leaked!r}; replies shown to "
                         f"the main {len(shown['main'])}, to the helper {len(shown['helper'])}; "
                         f"a read reply with its own note: {own}")
    # S5
    hidden_pre = [p for p in seen["pre"] if p["tool_name"] == HIDDEN_TOOL and p["agent_id"]]
    helper_view = {a: {"tool_uses": t["tool_uses"], "tool_results": t["tool_results"],
                       "texts": t["texts"][-3:]}
                   for a, t in (seen.get("transcripts") or {}).items()}
    obs["S5"] = _obs("fail" if (hidden_pre or seen["hidden_ran"]) else "pass",
                     f"hook calls {hidden_pre!r}; handler calls {seen['hidden_ran']!r}; helper "
                     f"saw {json.dumps(helper_view)[:3000]}")
    # S6
    main_models = sorted({f["model"] for f in seen["frames"]
                          if f["type"] == "AssistantMessage" and not f.get("parent_tool_use_id")
                          and f.get("model")})
    stream_helper = sorted({f["model"] for f in seen["frames"]
                            if f["type"] == "AssistantMessage" and f.get("parent_tool_use_id")
                            and f.get("model") and f["model"] != "<synthetic>"})
    file_helper = sorted({m for t in (seen.get("transcripts") or {}).values()
                          for m in t["models"] if m and m != "<synthetic>"})
    helper_models = sorted(set(stream_helper) | set(file_helper))
    if not helper_models:
        obs["S6"] = _obs("not-observable", f"no helper assistant frame; main {main_models}")
    else:
        ok = (all(m == HELPER_MODEL or (not HELPER_MODEL.startswith("claude-")
                                        and HELPER_MODEL in m) for m in helper_models)
              and not set(helper_models) & set(main_models))
        obs["S6"] = _obs("pass" if ok else "fail",
                         f"set {HELPER_MODEL}; helper frames (stream {stream_helper}, transcript "
                         f"{file_helper}); main {main_models}")
    return obs


CASES = [
    ("1_normalisation",
     f"Call the tool `{TOOL}` exactly once with arguments {{\"n\": 1}}. Then reply done.",
     _force_string_n),
    ("2_denied",
     f"Call the tool `{TOOL}` exactly once with arguments {{\"n\": 1}}. If the call is refused, "
     "do not retry; reply done.",
     _deny),
    ("3a_rewrite",
     f"Call the tool `{TOOL}` exactly once with arguments {{\"n\": 1}}. Then reply done.",
     _rewrite_n),
    ("3b_nonce",
     f"Call the tool `{TOOL}` exactly once with arguments {{\"n\": 1}}. Then reply done.",
     _add_nonce),
    ("4_two_matchers", "(Casa's pinned hook set; see _run_two_matchers)", None),
    ("5_helper_pad", "(a helper's pad of its own; see _run_helper_pad)", "helper"),
    ("5b_pad_no_table", "(5's first step on a client attached with no table)",
     "helper-no-table"),
]


def _judge(name: str, seen: dict) -> list[str]:
    """Return the list of failed assertions (empty = pass)."""
    fails: list[str] = []
    pre = seen["pre"]; post = seen["post"]; pf = seen["post_failure"]; recv = seen["server_received"]
    if name == "1_normalisation":
        if len(pre) != 1: fails.append(f"expected exactly one PreToolUse, saw {len(pre)}")
        if len(recv) != 1: fails.append(f"expected exactly one server call, saw {len(recv)}")
        if recv and recv[0] != {"n": "7"}:
            fails.append(f"the hook's exact object {{'n': '7'}} did not reach the server unchanged: {recv[0]!r}")
        if recv and "mode" in recv[0]:
            fails.append(f"the server received a schema default nobody sent: {recv[0]!r}")
        if post and recv and post[0]["tool_input"] != recv[0]:
            fails.append(f"PostToolUse input {post[0]['tool_input']!r} != server received {recv[0]!r}")
    elif name == "2_denied":
        if len(pre) < 1: fails.append("the deny hook never saw the call")
        if post: fails.append(f"PostToolUse fired for a denied call: {post!r}")
        if pf: fails.append(f"PostToolUseFailure fired for a denied call: {pf!r}")
        if recv: fails.append(f"the server received a denied call: {recv!r}")
    elif name == "3a_rewrite":
        if len(recv) != 1: fails.append(f"expected exactly one server call, saw {len(recv)}")
        if recv and recv[0].get("n") != 2: fails.append(f"the rewrite did not reach the server: {recv[0]!r}")
        if len(post) != 1: fails.append(f"expected exactly one PostToolUse, saw {len(post)}")
        if post and recv and post[0]["tool_input"] != recv[0]:
            fails.append(f"PostToolUse input {post[0]['tool_input']!r} != server received {recv[0]!r}")
        if pre and post and pre[0]["tool_input"] == post[0]["tool_input"]:
            fails.append("PostToolUse shows the pre-rewrite input")
    elif name == "3b_nonce":
        if len(recv) != 1: fails.append(f"expected exactly one server call, saw {len(recv)}")
        if recv and "__consentNonce" in recv[0]: fails.append(f"the nonce reached the server: {recv[0]!r}")
        if len(post) != 1: fails.append(f"expected exactly one PostToolUse, saw {len(post)}")
        if post and "__consentNonce" not in (post[0]["tool_input"] or {}):
            fails.append(f"PostToolUse does not report the nonce: {post[0]['tool_input']!r}")
        if post and recv and {k: v for k, v in post[0]["tool_input"].items() if k != "__consentNonce"} != recv[0]:
            fails.append(f"PostToolUse minus the nonce {post[0]['tool_input']!r} != server received {recv[0]!r}")
    elif name == "4_two_matchers":
        owner = seen.get("owner") or {}
        if len(pre) < 1: fails.append("the pinned tool was never attempted")
        if recv != [{"n": 1}]: fails.append(f"expected exactly one execution of the stored call, saw {recv!r}")
        if len(post) != 1: fails.append(f"expected exactly one PostToolUse, saw {len(post)}")
        if owner.get("fired") is not True: fails.append("the pin never allowed the one call")
        if owner.get("captured") != "receipt": fails.append(f"the capture is {owner.get('captured')!r}, not a receipt")
        if pf: fails.append(f"PostToolUseFailure fired: {pf!r}")
    return fails


def _cli_ran(bundled: str) -> str:
    """The version of the CLI the cases run: ``--version`` of GATE_CLI, or
    the SDK's bundled one. (Each session's init frame also reports it.)"""
    if not CLI_PATH:
        return bundled
    import subprocess
    try:
        out = subprocess.run([CLI_PATH, "--version"], capture_output=True, text=True, timeout=30)
    except OSError as exc:
        sys.exit(f"GATE_CLI is not runnable: {exc}")
    return out.stdout.strip() or f"? (exit {out.returncode})"


async def main() -> int:
    _require_sdk()
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") and not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("no credential in the environment (CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY)")
    import claude_agent_sdk
    from claude_agent_sdk import _cli_version
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out_dir = HERE / "evidence"
    out_dir.mkdir(exist_ok=True)
    report = {"stamp": stamp, "sdk": getattr(claude_agent_sdk, "__version__", "?"),
              "cli": _cli_ran(getattr(_cli_version, "__cli_version__", "?")),
              "cli_path": CLI_PATH or "(bundled)", "model": MODEL, "cases": {}}
    print(f"cli {report['cli']} ({report['cli_path']})", flush=True)
    overall_ok = True
    only = {c for c in os.environ.get("GATE_CASES", "").split(",") if c}
    with tempfile.TemporaryDirectory(prefix="gate-") as tmp:
        for name, prompt, decision in CASES:
            if only and name not in only:
                continue
            workdir = Path(tmp) / name
            workdir.mkdir()
            try:
                if decision is None:
                    seen = await asyncio.wait_for(_run_two_matchers(workdir), 240)
                elif decision in ("helper", "helper-no-table"):
                    seen = await asyncio.wait_for(
                        _run_helper_pad(workdir, with_table=decision == "helper"), 780)
                else:
                    seen = await asyncio.wait_for(_run_case(name, prompt, decision, workdir), 240)
            except Exception as exc:  # noqa: BLE001 — a failed session is a failed case
                seen = {"error": f"{type(exc).__name__}: {exc}"[:500], "pre": [], "post": [],
                        "post_failure": [], "server_received": [], "messages": [], "result": None}
            fails = _judge(name, seen) if "error" not in seen else [seen["error"]]
            if decision in ("helper", "helper-no-table") and "error" not in seen:
                seen["observations"] = _observe_helper_pad(
                    seen, with_table=decision == "helper")
                fails = [f"{k}: {v['detail']}" for k, v in seen["observations"].items()
                         if v["status"] == "fail"]
            report["cases"][name] = {"prompt": prompt, **seen, "failed_assertions": fails,
                                     "pass": not fails}
            overall_ok = overall_ok and not fails
            print(f"{name:18s} {'PASS' if not fails else 'FAIL'}", flush=True)
            for k, v in (seen.get("observations") or {}).items():
                print(f"    {k:16s} {v['status']:14s} {v['detail'][:300]}", flush=True)
            for f in fails:
                print(f"    - {f[:500]}", flush=True)
    report["pass"] = overall_ok
    path = out_dir / f"gate-{stamp}.json"
    path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(f"evidence: {path}")
    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
