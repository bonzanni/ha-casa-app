"""Plugin declarations and direct calls for record names on approval cards."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import card_lookup as cl
import plugin_continuations as pc
import plugin_store
import tool_descriptions as td
from approval_card import CardLine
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
            artifact="art-1", tools=("describe_call", "forget")) -> ResolvedPlugin:
    root.mkdir(parents=True, exist_ok=True)
    (root / "srv.py").write_text(DESCRIBE_SERVER)
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {name: {
        "command": sys.executable, "args": ["${CLAUDE_PLUGIN_ROOT}/srv.py"],
        "env": {"CALLS_OUT": str(root / "calls.jsonl"), "PID_OUT": str(root / "pid"),
                "TOOLS": json.dumps(tools),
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


def test_the_limits_are_the_agreed_ones():
    assert (cl.LOOKUP_BUDGET_S, cl.LINES_MAX, cl.LABEL_MAX, cl.VALUE_MAX) == (4.0, 3, 32, 120)


def test_parse_keeps_label_and_value():
    assert cl.parse_answer('{"lines":[{"label":"Account","value":"Savings, ING"}]}') == (CardLine("Account", "Savings, ING"),)


def test_parse_ignores_other_keys():
    text = '{"lines":[{"label":"A","value":"b","argument":"x","sensitive":true}],"text":"SANDBOX"}'
    assert cl.parse_answer(text) == (CardLine("A", "b"),)


@pytest.mark.parametrize("oversized", [{"label": "x" * 33, "value": "b"},
                                       {"label": "A", "value": "x" * 121}])
def test_parse_drops_only_the_line_that_does_not_fit(oversized):
    rows = [{"label": "A", "value": "first"}, oversized, {"label": "B", "value": "last"}]
    assert cl.parse_answer(json.dumps({"lines": rows})) == (CardLine("A", "first"), CardLine("B", "last"))


def test_parse_is_quick_on_long_runs():
    for value, expected in [("Account" + " " * 2_000_000 + "value", (CardLine("B", "last"),)),
                            ("\n" * 1_000_000 + "ok", (CardLine("A", "ok"), CardLine("B", "last")))]:
        text = json.dumps({"lines": [{"label": "A", "value": value}, {"label": "B", "value": "last"}]})
        start = time.monotonic()
        assert cl.parse_answer(text) == expected
        assert time.monotonic() - start < 0.5


def test_parse_survives_deep_nesting():
    assert cl.parse_answer("[" * 10_000 + "]" * 10_000) == ()


def test_parse_keeps_at_most_three():
    rows = [{"label": "A", "value": str(i)} for i in range(5)]
    assert cl.parse_answer(json.dumps({"lines": rows})) == (
        CardLine("A", "0"), CardLine("A", "1"), CardLine("A", "2"))


def test_parse_skips_a_line_out_of_shape():
    rows = ["bad", {"label": "A"}, {"label": 7, "value": "b"}, {"label": "", "value": "b"},
            {"label": "A", "value": "   "}]
    rows.extend({"label": "A", "value": v} for v in (7, True, None, ["x"], {"a": 1}))
    rows.append({"label": "B", "value": "last"})
    assert cl.parse_answer(json.dumps({"lines": rows})) == (CardLine("B", "last"),)


@pytest.mark.parametrize("field,limit", [("label", 32), ("value", 120)])
def test_parse_limits_are_inclusive(field, limit):
    def row(text):
        return {"label": "A", "value": "b", field: text}

    full = "x" * limit
    astral = "🏦" * limit
    rows = [row(full), row(full + "x"), row(astral), row(full[:-1] + "\u202e"),
            row("  \n" + full + " \n ")]
    assert cl.parse_answer(json.dumps({"lines": rows})) == (
        CardLine(**row(full)), CardLine(**row(astral)), CardLine(**row(full)))


@pytest.mark.parametrize("field", ["label", "value"])
def test_parse_cleans_label_and_value_alike(field):
    for raw, clean in [("Sav\n ings", "Sav ings"), ("a\r\n\r\nb", "a b"), ("a\n \nb", "a b"),
                       ("Account  12", "Account  12"), ("safe\u202egpj", r"safe\u202egpj")]:
        row = {"label": "A", "value": "b", field: raw}
        assert cl.parse_answer(json.dumps({"lines": [row]})) == (CardLine(**{**row, field: clean}),)


def test_parse_of_anything_else_is_no_lines():
    valid = '{"lines":[{"label":"A","value":"b"}]}'
    for text in ("", "not json", "[]", '{"lines": 3}', '{"line": []}', "Error: " + valid,
                 f"```json\n{valid}\n```"):
        assert cl.parse_answer(text) == ()


def test_a_long_ignored_key_costs_no_line():
    text = json.dumps({"lines": [{"label": "A", "value": "b"}], "text": "x" * 5_000_000})
    start = time.monotonic()
    assert cl.parse_answer(text) == (CardLine("A", "b"),)
    assert time.monotonic() - start < 0.5


_ANSWER = '{"lines":[{"label":"Account","value":"Savings, ING"}]}'
_LINES = (CardLine("Account", "Savings, ING"),)


async def test_lookup_asks_once_with_the_tool_and_its_arguments(tmp_path):
    rp = _plugin(tmp_path / "p", answer='{"lines":[{"label":"Account","value":"Savings, ING"}]}')
    try:
        lines = await cl.lookup(rp, "describe_call", "forget", {"account_id": "3f9c"})
    finally:
        await cl.drain()
    assert lines == (CardLine("Account", "Savings, ING"),)
    assert _calls(rp) == [{"tool": "describe_call", "args": {"tool": "forget", "arguments": {"account_id": "3f9c"}}}]


async def test_nothing_is_remembered_between_lookups(tmp_path):
    rp = _plugin(tmp_path / "p", answer=_ANSWER)
    args = {"account_id": "3f9c"}
    try:
        assert await cl.lookup(rp, "describe_call", "forget", args) == _LINES
        _set_answer(rp, '{"lines":[{"label":"Account","value":"Current"}]}')
        assert await cl.lookup(rp, "describe_call", "forget", args) == (CardLine("Account", "Current"),)
    finally:
        await cl.drain()
    assert _calls(rp) == [{"tool": "describe_call", "args": {"tool": "forget", "arguments": args}}] * 2


def _logs(caplog):
    return [record for record in caplog.records if record.name == "card_lookup"]


@pytest.mark.parametrize("case,reason,calls", [
    ("error", "error answer", 1),
    ("unserved", "failed: LookupError", 0),
    ("slow", "no answer in time", 1),
    ("malformed", "answer not readable", 1),
    ("two_servers", "no single stdio server", 0),
    ("gone", "no single stdio server", 0),
    ("no_program", "failed: ", 0),
])
async def test_each_failure_gives_no_lines_one_log_line_and_no_retry(
        tmp_path, monkeypatch, caplog, case, reason, calls):
    root = tmp_path / "p"
    rp = _plugin(root, answer="not json" if case == "malformed" else _ANSWER,
                 is_error=case == "error", delay=5 if case == "slow" else 0)
    if case == "slow":
        monkeypatch.setattr(cl, "LOOKUP_BUDGET_S", 0.4)
    elif case == "gone":
        shutil.rmtree(rp.path)
    elif case in ("two_servers", "no_program"):
        config = root / ".mcp.json"
        servers = json.loads(config.read_text())["mcpServers"]
        if case == "two_servers":
            servers["second"] = servers[rp.name]
        else:
            servers[rp.name]["command"] = str(root / "no-such-program")
        config.write_text(json.dumps({"mcpServers": servers}))

    with caplog.at_level(logging.INFO, logger="card_lookup"):
        try:
            assert await cl.lookup(rp, "other" if case == "unserved" else "describe_call", "forget", {}) == ()
        finally:
            await cl.drain()
    record, = _logs(caplog)
    assert record.levelno == logging.INFO
    assert rp.name in record.getMessage() and reason in record.getMessage()
    assert len(_calls(rp)) == calls


async def test_an_empty_answer_logs_nothing(tmp_path, caplog):
    rp = _plugin(tmp_path / "p")
    with caplog.at_level(logging.INFO, logger="card_lookup"):
        try:
            assert await cl.lookup(rp, "describe_call", "forget", {}) == ()
        finally:
            await cl.drain()
    assert _logs(caplog) == []
    assert len(_calls(rp)) == 1


async def test_one_budget_covers_start_and_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "LOOKUP_BUDGET_S", 1.0)
    rp = _plugin(tmp_path / "p", answer=_ANSWER, init_delay=0.7, delay=0.7)
    start = time.monotonic()
    try:
        assert await cl.lookup(rp, "describe_call", "forget", {}) == ()
        assert time.monotonic() - start < 2.0
        # A late answer must still let the call finish shutting down on its own.
        await _wait_for_teardown()
    finally:
        await cl.drain()
    assert len(_calls(rp)) == 1


async def test_a_timely_answer_does_not_wait_for_the_server_to_exit(tmp_path):
    rp = _plugin(tmp_path / "p", answer=_ANSWER, exit_delay=1.5)
    start = time.monotonic()
    try:
        assert await cl.lookup(rp, "describe_call", "forget", {}) == _LINES
        assert time.monotonic() - start < 1.0
        assert cl._TASKS
    finally:
        await cl.drain()
    assert not cl._TASKS
    assert len(_calls(rp)) == 1


async def test_drain_ends_a_lookup_still_tearing_down(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "LOOKUP_BUDGET_S", 0.3)
    rp = _plugin(tmp_path / "p", delay=30)
    try:
        assert await cl.lookup(rp, "describe_call", "forget", {}) == ()
        assert cl._TASKS
        # The timed-out call is already shutting its server down. A drain that
        # cancelled it a second time would stop that and wait for the server.
        await asyncio.sleep(0.3)
        start = time.monotonic()
    finally:
        await cl.drain()
    assert time.monotonic() - start < 6.0
    assert not cl._TASKS
    assert len(_calls(rp)) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(_pid(rp), 0)


async def _wait_for_teardown():
    async with asyncio.timeout(8):
        while cl._TASKS:
            await asyncio.sleep(0.01)


async def test_a_timed_out_lookup_shuts_its_server_down_by_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "LOOKUP_BUDGET_S", 0.3)
    rp = _plugin(tmp_path / "p", delay=30)
    try:
        assert await cl.lookup(rp, "describe_call", "forget", {}) == ()
        await _wait_for_teardown()
        assert len(_calls(rp)) == 1
        with pytest.raises(ProcessLookupError):
            os.kill(_pid(rp), 0)
    finally:
        await cl.drain()


async def test_cancelling_a_lookup_leaves_its_call_tracked(tmp_path):
    rp = _plugin(tmp_path / "p", delay=30)
    task = asyncio.create_task(cl.lookup(rp, "describe_call", "forget", {}))
    try:
        try:
            async with asyncio.timeout(3):
                while not _calls(rp):
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert cl._TASKS
        # Nothing drains here: the cancelled lookup ends its own call.
        await _wait_for_teardown()
    finally:
        await cl.drain()
    assert not cl._TASKS
    assert len(_calls(rp)) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(_pid(rp), 0)


async def test_plugin_for_gives_the_plugin_of_that_artifact_only(tmp_path):
    first = _plugin(tmp_path / "first", artifact="art-1", tools=("forget",))
    second = _plugin(tmp_path / "second", artifact="art-2", tools=("forget",))
    td._reset_for_tests()
    td.bind_loop(asyncio.get_running_loop())
    td.schedule_fill(SimpleNamespace(plugins=[first, second]))
    await asyncio.sleep(0)
    try:
        for rp in (first, second):
            assert await td.described(rp.artifact_id, "forget") is not None
            assert _calls(rp) == []
        assert td.plugin_for("art-1") is first
        assert td.plugin_for("art-2") is second
        assert td.plugin_for("nope") is None
    finally:
        await asyncio.gather(*td._tasks)
        td._reset_for_tests()                  # the registry is process-wide: leave it empty


def test_for_call_is_none_without_a_declaration(tmp_path, monkeypatch):
    rp = _plugin(tmp_path / "p", declare=None)
    monkeypatch.setattr(td, "plugin_for", lambda aid: rp)
    assert cl.for_call(rp.artifact_id, "forget", {}) is None


def test_for_call_is_none_for_an_unknown_artifact(monkeypatch):
    monkeypatch.setattr(td, "plugin_for", lambda aid: None)
    assert cl.for_call("nope", "forget", {}) is None


def test_for_call_reports_an_invalid_declaration_once(tmp_path, monkeypatch, caplog):
    rp = _plugin(tmp_path / "p", declare=7, artifact="invalid")
    monkeypatch.setattr(td, "plugin_for", lambda aid: rp)
    with caplog.at_level(logging.INFO, logger="card_lookup"):
        for _ in range(2):
            assert cl.for_call(rp.artifact_id, "forget", {}) is None
    record, = _logs(caplog)
    assert record.levelno == logging.INFO and rp.name in record.getMessage()


def test_for_call_never_raises(tmp_path, monkeypatch):
    rp = _plugin(tmp_path / "p", artifact="broken")
    monkeypatch.setattr(td, "plugin_for", lambda aid: rp)

    def broken(manifest):
        raise RuntimeError("unreadable declaration")

    monkeypatch.setattr(plugin_store, "manifest_describe_tool", broken)
    assert cl.for_call(rp.artifact_id, "forget", {}) is None


async def test_for_call_starts_nothing_until_called(tmp_path, monkeypatch):
    rp = _plugin(tmp_path / "p", answer=_ANSWER)
    monkeypatch.setattr(td, "plugin_for", lambda aid: rp)
    ask = cl.for_call(rp.artifact_id, "forget", {})
    assert _calls(rp) == [] and not (Path(rp.path) / "pid").exists()
    try:
        assert await ask() == _LINES
    finally:
        await cl.drain()
    assert len(_calls(rp)) == 1


# -- Casa's stop and a server that lingers after its input closes (#1834) -----------------

def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.fixture
async def casa_cancels():
    """Each cancel of a plugin call that Casa's own code requests. The client library
    cancels the same task from inside its scopes, so the task's own count says nothing."""
    seen: list[str] = []

    class _Task(asyncio.tasks._PyTask):
        def cancel(self, msg=None):
            caller = sys._getframe(1).f_code.co_filename
            if "call_plugin_tool" in repr(self.get_coro()) and "site-packages" not in caller:
                seen.append(Path(caller).name)
            return super().cancel(msg)

    loop = asyncio.get_running_loop()
    loop.set_task_factory(lambda loop, coro, **kw: _Task(coro, loop=loop, **kw))
    yield seen
    loop.set_task_factory(None)


async def _closing(task):
    for _ in range(400):
        if task in pc._CLOSING:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the call never left its session")


async def _call(rp, **kw):
    """A tracked plugin call as the lookup and the stop call start it."""
    handed = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(pc.call_plugin_tool(
        pc.sweep_server(rp), "describe_call", {"tool": "forget", "arguments": {}},
        handed=handed, **kw))
    return task, handed


async def _in_the_call(rp):
    for _ in range(400):
        if _calls(rp):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the server never got the call")


async def test_a_stop_right_after_an_answer_does_not_wait_for_a_lingering_server(tmp_path,
                                                                                 casa_cancels):
    rp = _plugin(tmp_path / "p", answer=_ANSWER, exit_delay=30)
    assert await cl.lookup(rp, "describe_call", "forget", {}) == _LINES
    await asyncio.sleep(0.3)
    start = time.monotonic()
    await cl.drain()
    assert casa_cancels == []                     # left to the client's own shutdown
    # The client's own sequence ended the server (two seconds, then it is terminated):
    # well under the drain's grace, after which the call would be cancelled.
    assert time.monotonic() - start < pc.DRAIN_GRACE_S - 0.5
    assert not cl._TASKS
    assert _gone(_pid(rp))


async def test_a_call_that_failed_before_its_answer_is_left_to_shut_down_too(tmp_path, casa_cancels):
    rp = _plugin(tmp_path / "p", tools=("forget",), exit_delay=30)    # the describe tool is not served
    task, handed = await _call(rp)
    await _closing(task)
    assert not handed.done()
    start = time.monotonic()
    await pc.drain_calls({task})
    assert casa_cancels == []
    assert time.monotonic() - start < pc.DRAIN_GRACE_S - 0.5
    assert isinstance(task.exception(), BaseException) and _gone(_pid(rp))


async def test_a_call_that_is_shutting_its_server_down_is_not_cancelled(tmp_path):
    rp = _plugin(tmp_path / "p", answer=_ANSWER, exit_delay=30)
    task, handed = await _call(rp)
    assert await handed == _ANSWER
    await asyncio.sleep(0.1)
    start = time.monotonic()
    assert pc.cancel_call(task) is False
    assert task.cancelling() == 0
    assert await task == _ANSWER
    assert time.monotonic() - start < 4.5
    assert _gone(_pid(rp))


async def test_a_call_waiting_for_its_answer_is_cancelled_once(tmp_path):
    rp = _plugin(tmp_path / "p", delay=30)
    task, _handed = await _call(rp)
    await _in_the_call(rp)
    start = time.monotonic()
    assert pc.cancel_call(task) is True
    assert pc.cancel_call(task) is False          # a second cancel would land in the shutdown
    assert task.cancelling() == 1
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - start < 4.5
    assert _gone(_pid(rp))


async def test_a_lookup_cut_off_during_the_stop_cancels_its_call_once(tmp_path, monkeypatch,
                                                                      casa_cancels):
    """The stop's drain and the lookup's own budget both end the same call: one cancel."""
    monkeypatch.setattr(cl, "LOOKUP_BUDGET_S", 0.6)
    rp = _plugin(tmp_path / "p", delay=30)
    looking = asyncio.create_task(cl.lookup(rp, "describe_call", "forget", {}))
    await _in_the_call(rp)
    draining = asyncio.create_task(cl.drain())    # cancels the call ...
    assert await looking == ()                    # ... and then the budget runs out
    await draining
    assert casa_cancels == ["plugin_continuations.py"]
    assert not cl._TASKS and _gone(_pid(rp))


async def test_a_cancelled_lookup_cancels_its_call_once(tmp_path, casa_cancels):
    rp = _plugin(tmp_path / "p", delay=30)
    looking = asyncio.create_task(cl.lookup(rp, "describe_call", "forget", {}))
    await _in_the_call(rp)
    [call] = cl._TASKS
    assert pc.cancel_call(call) is True           # as the stop's drain does
    looking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await looking
    await cl.drain()
    assert casa_cancels == ["plugin_continuations.py"]
    assert _gone(_pid(rp))


async def test_the_drain_ends_a_shutdown_that_does_not_end_by_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "DRAIN_GRACE_S", 0.5)
    rp = _plugin(tmp_path / "p", answer=_ANSWER, exit_delay=30)
    task, handed = await _call(rp)
    assert await handed == _ANSWER
    await asyncio.sleep(0.3)
    task.cancel()             # a cancel inside the shutdown: nothing ends the server now
    await asyncio.sleep(0.2)
    start = time.monotonic()
    await pc.drain_calls({task})
    assert 0.4 < time.monotonic() - start < 2.5
    assert task.done() and _gone(_pid(rp))


async def test_a_call_that_has_ended_is_not_cancelled():
    async def _ended():
        return "x"
    task = asyncio.create_task(_ended())
    assert await task == "x"
    assert pc.cancel_call(task) is False


async def test_the_drain_of_nothing_returns_at_once():
    start = time.monotonic()
    await pc.drain_calls(set())
    assert time.monotonic() - start < 0.1
