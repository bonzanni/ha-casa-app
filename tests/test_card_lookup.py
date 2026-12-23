"""Plugin declarations and direct calls for record names on approval cards."""
from __future__ import annotations

import asyncio
import inspect
import json
import sys
from pathlib import Path

import pytest

import plugin_continuations as pc
import plugin_store
from plugin_registry import ResolvedPlugin

DESCRIBE_SERVER = r'''
import json, os, sys, time
from pathlib import Path

root = Path(__file__).parent
Path(os.environ["PID_OUT"]).write_text(str(os.getpid()))
calls = os.environ["CALLS_OUT"]
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    if msg.get("method") == "initialize":
        time.sleep(float(os.environ.get("INIT_DELAY", "0")))
        res = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
               "serverInfo": {"name": "bank-feed", "version": "0"}}
    elif msg.get("method") == "tools/list":
        names = json.loads(os.environ.get("TOOLS", '["describe_call", "forget"]'))
        res = {"tools": [{"name": name, "inputSchema": {"type": "object"}} for name in names]}
    elif msg.get("method") == "tools/call":
        args = msg["params"].get("arguments") or {}
        with open(calls, "a") as fh:
            fh.write(json.dumps({"tool": msg["params"]["name"], "args": args}) + "\n")
        time.sleep(float(os.environ.get("DELAY", "0")))
        answer = (root / "answer.txt").read_text(encoding="utf-8")
        res = {"content": [{"type": "text", "text": answer}]}
        if (root / "is_error").exists():
            res["isError"] = True
    elif mid is not None:
        res = {}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}), flush=True)
time.sleep(float(os.environ.get("EXIT_DELAY", "0")))
'''


def _plugin(root: Path, *, answer='{"lines": []}', is_error=False, delay=0.0, init_delay=0.0,
            exit_delay=0.0, declare="describe_call", protected=("forget",), name="bank-feed",
            artifact="art-1") -> ResolvedPlugin:
    root.mkdir(parents=True, exist_ok=True)
    (root / "srv.py").write_text(DESCRIBE_SERVER)
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {name: {
        "command": sys.executable, "args": ["${CLAUDE_PLUGIN_ROOT}/srv.py"],
        "env": {"CALLS_OUT": str(root / "calls.jsonl"), "PID_OUT": str(root / "pid"),
                "DELAY": str(delay), "INIT_DELAY": str(init_delay), "EXIT_DELAY": str(exit_delay)}}}}))
    if is_error:
        (root / "is_error").touch()
    manifest = _manifest(protectedTools=list(protected))
    manifest["name"] = name
    if declare is not None:
        manifest["casa"]["describeTool"] = declare
    rp = ResolvedPlugin(name=name, artifact_id=artifact, path=str(root), version="0.1.0",
                        manifest=manifest)
    _set_answer(rp, answer)
    return rp


def _calls(rp) -> list[dict]:
    path = Path(rp.path) / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _set_answer(rp, text):
    (Path(rp.path) / "answer.txt").write_text(text, encoding="utf-8")


def _pid(rp) -> int:
    return int((Path(rp.path) / "pid").read_text())


async def test_describe_server_records_the_call_and_returns_its_answer(tmp_path):
    answer = '{"lines": [{"label": "Account", "value": "Savings"}]}'
    rp = _plugin(tmp_path / "p", answer=answer)
    args = {"tool": "forget", "arguments": {"account_id": "3f9c"}}
    assert await pc.call_plugin_tool(pc.sweep_server(rp), "describe_call", args) == answer
    assert _calls(rp) == [{"tool": "describe_call", "args": args}]
    assert _pid(rp) > 0


async def test_an_error_answer_is_refused_when_asked(tmp_path):
    rp = _plugin(tmp_path / "p", answer='{"lines": [{"label": "A", "value": "b"}]}', is_error=True)
    with pytest.raises(pc.PluginToolError):                       # the plain type, not a group
        await pc.call_plugin_tool(pc.sweep_server(rp), "describe_call", {}, reject_error=True)


async def test_a_waiting_caller_learns_of_an_error_answer_at_once(tmp_path):
    rp = _plugin(tmp_path / "p", is_error=True, exit_delay=1.5)
    handed = asyncio.get_running_loop().create_future()
    task = asyncio.ensure_future(pc.call_plugin_tool(pc.sweep_server(rp), "describe_call", {},
                                                     handed=handed, reject_error=True))
    await asyncio.wait({handed}, timeout=1.0)
    assert handed.done() and isinstance(handed.exception(), pc.PluginToolError) and not task.done()
    with pytest.raises(pc.PluginToolError):
        await task


async def test_an_error_answer_is_text_by_default(tmp_path):
    rp = _plugin(tmp_path / "p", answer="oops", is_error=True)
    assert await pc.call_plugin_tool(pc.sweep_server(rp), "describe_call", {}) == "oops"


def _manifest(tools=None, **casa):
    tools = tools or {"describe_call": {"result": "safe"}, "forget": {"result": "safe"}}
    return {"name": "bank-feed", "casa": {"resultContract": {"version": 1, "tools": tools}, **casa}}


def test_absent_declaration_is_none():
    assert plugin_store.manifest_describe_tool(_manifest()) is None


def test_a_valid_declaration_names_the_tool():
    assert plugin_store.manifest_describe_tool(_manifest(describeTool="describe_call")) == "describe_call"


S = {"result": "safe"}


@pytest.mark.parametrize("manifest", [
    _manifest(describeTool=7),                                                    # not a tool name
    _manifest(describeTool="not_in_contract"),                                    # no contract entry
    _manifest(describeTool="forget", protectedTools=["forget"]),                  # a protected tool
    _manifest(describeTool="describe_call", protectedTools=["forget", "describe.call"]),   # protected once their name is sanitised
    _manifest({"describe.call": S}, describeTool="describe.call", protectedTools=["describe_call"]),  # ... once ours is
    {"name": "bank-feed", "casa": {"describeTool": "describe_call"}},             # no result contract at all
    _manifest({"record_describe": S}, describeTool="record.describe"),            # contract entry only under the sanitised spelling
    _manifest({"setup_account": S}, describeTool="setup_account", setupTool="setup_account"),
    _manifest({"setup.account": S}, describeTool="setup.account", setupTool="setup_account"),   # the setup tool once sanitised
    _manifest({"erase_all": S}, describeTool="erase_all", eraseTool="erase_all"),
    _manifest({"erase_data": S}, describeTool="erase_data", eraseDataOnlyTool="erase_data"),
    _manifest({"describe_call": {"result": "safe", "callsCasa": True}, "forget": S}, describeTool="describe_call"),
    _manifest({"fetch": {"result": "capability", "provides": ["link"]},
               "describe_call": {"result": "safe", "consumes": {"l": "link"}}}, describeTool="describe_call"),
    _manifest({"describe_call": {"result": "capability", "provides": ["link"]}}, describeTool="describe_call"),
])
def test_an_invalid_declaration_raises_its_own_reason(manifest):
    # each manifest passes the validators that exist today, so the refusal is the new function's
    for check in (plugin_store.manifest_result_contract, plugin_store.manifest_protected_tools,
                  plugin_store.manifest_setup_tool, plugin_store.manifest_erase_tool,
                  plugin_store.manifest_erase_data_only_tool):
        check(manifest)
    with pytest.raises(plugin_store.StoreError) as exc:
        plugin_store.manifest_describe_tool(manifest)
    assert exc.value.reason_code == "describe_tool_invalid"


def test_a_dotted_name_is_a_valid_declaration():
    assert plugin_store.manifest_describe_tool(_manifest({"record.describe": S}, describeTool="record.describe",
                                                         protectedTools=["account__forget"])) == "record.describe"


@pytest.mark.parametrize("declare", [7, "forget"])
def test_an_invalid_declaration_refuses_no_install(tmp_path, declare):
    manifest = _manifest(describeTool=declare, protectedTools=["forget"])
    manifest["version"] = "0.1.0"
    folder = tmp_path / ".claude-plugin"
    folder.mkdir()
    (folder / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert plugin_store.validate_manifest(tmp_path, "bank-feed") == manifest


def test_the_store_reads_the_key_in_one_place_only():
    src = inspect.getsource(plugin_store)
    own = inspect.getsource(plugin_store.manifest_describe_tool)
    assert src.count("describeTool") == own.count("describeTool")      # no other reader: not validate_manifest, not artifact_verdict
    assert src.count("manifest_describe_tool(") == 1                   # its def; the store never calls it
