"""S6 §3.1 — a scheduled entry may target a plugin job: the schema admits `job`/`task`/`context`,
exactly one of prompt | prompt_file | job per scheduled type (date: prompt | job), task/context
require job, a job entry forbids clearance and requires channel telegram, webhook forbids them;
the one constructor carries the fields (INV-TRIG-022)."""
from __future__ import annotations

import json
import pathlib

import jsonschema
import pytest

import reminders
import tools as tools_mod

SCHEMA = json.loads(pathlib.Path("casa/rootfs/opt/casa/defaults/schema/triggers.v1.json").read_text())


def _doc(trigger: dict, version: int = 2) -> dict:
    return {"schema_version": version, "triggers": [trigger]}


def _ok(trigger):
    jsonschema.validate(_doc(trigger), SCHEMA)


def _bad(trigger):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_doc(trigger), SCHEMA)


CRON_JOB = {"name": "quarterly-check", "type": "cron", "schedule": "0 7 * * 1", "channel": "telegram",
            "job": "quarterly-accounting:quarterly-check", "task": "Run the weekly check.", "context": ""}
DATE_JOB = {"name": "once", "type": "date", "at": "2026-11-01T07:00:00+01:00", "one_shot": True,
            "channel": "telegram", "job": "quarterly-accounting:quarterly-check"}
INTERVAL_JOB = {"name": "every", "type": "interval", "minutes": 60, "channel": "telegram",
                "job": "quarterly-accounting:quarterly-check"}


@pytest.mark.parametrize("entry", [CRON_JOB, DATE_JOB, INTERVAL_JOB])
def test_a_job_entry_validates_as_cron_date_and_interval(entry):
    _ok(entry)


def test_a_date_job_entry_no_longer_needs_a_prompt_and_still_forbids_prompt_file():
    _ok(DATE_JOB)
    _bad({**DATE_JOB, "prompt_file": "x.md"})
    _bad({k: v for k, v in DATE_JOB.items() if k != "job"})          # neither prompt nor job


@pytest.mark.parametrize("entry", [CRON_JOB, DATE_JOB, INTERVAL_JOB])
def test_a_job_entry_forbids_clearance_and_requires_the_telegram_channel(entry):
    _bad({**entry, "clearance": "family"})
    _bad({**entry, "channel": "voice"})


def test_a_prompt_entry_still_carries_clearance_as_today():
    _ok({"name": "p", "type": "cron", "schedule": "0 7 * * 1", "channel": "telegram",
         "prompt": "hello", "clearance": "family"})
    _ok({"name": "v", "type": "cron", "schedule": "0 7 * * 1", "channel": "voice", "prompt": "hello"})


@pytest.mark.parametrize("entry", [CRON_JOB, DATE_JOB, INTERVAL_JOB])
def test_job_and_prompt_together_are_refused(entry):
    _bad({**entry, "prompt": "and a prompt"})


@pytest.mark.parametrize("base", [
    {"name": "c", "type": "cron", "schedule": "0 7 * * 1", "channel": "telegram", "prompt": "p"},
    {"name": "i", "type": "interval", "minutes": 5, "channel": "telegram", "prompt": "p"},
    {"name": "d", "type": "date", "at": "2026-11-01T07:00:00+01:00", "one_shot": True, "channel": "telegram", "prompt": "p"},
])
def test_task_or_context_without_job_is_refused_on_every_scheduled_type(base):
    _ok(base)
    _bad({**base, "task": "t"})
    _bad({**base, "context": "c"})


def test_a_webhook_entry_may_not_carry_job_task_or_context():
    base = {"name": "w", "type": "webhook", "auth": {"mode": "static_header", "header": "X-K"}}
    _ok(base)
    for extra in ({"job": "a:b"}, {"task": "t"}, {"context": "c"}):
        _bad({**base, **extra})


def test_task_and_context_are_bounded_like_start_jobs_arguments():
    _bad({**CRON_JOB, "task": "x" * 4001})
    _bad({**CRON_JOB, "context": "x" * 8001})
    _bad({**CRON_JOB, "job": "no-colon"})


def test_the_one_constructor_carries_job_task_and_context():
    spec = reminders.spec_from_entry(CRON_JOB)
    assert (spec.job, spec.task, spec.context) == ("quarterly-accounting:quarterly-check", "Run the weekly check.", "")
    plain = reminders.spec_from_entry({"name": "p", "type": "cron", "schedule": "* * * * *", "channel": "telegram", "prompt": "hi"})
    assert (plain.job, plain.task, plain.context) == ("", "", "")


def test_the_typed_surface_mirrors_the_three_keys():
    assert {"job", "task", "context"} <= set(tools_mod._TRIGGER_ENTRY_FIELDS)


# --- an entry that names whose chat session gets its request (`to`) ---------------------------

CRON_TO = {"name": "bank-sync", "type": "cron", "schedule": "0 7 * * *", "channel": "telegram",
           "to": "finance", "prompt": "Run the daily bank sync."}
INTERVAL_TO = {"name": "every", "type": "interval", "minutes": 60, "channel": "telegram",
               "to": "finance", "prompt_file": "prompts/every.md"}


@pytest.mark.parametrize("entry", [CRON_TO, INTERVAL_TO])
def test_a_to_entry_validates_with_a_prompt_or_a_prompt_file(entry):
    _ok(entry)


@pytest.mark.parametrize("entry", [CRON_TO, INTERVAL_TO])
def test_a_to_entry_needs_exactly_one_prompt(entry):
    _bad({k: v for k, v in entry.items() if k not in ("prompt", "prompt_file")})
    _bad({**entry, "prompt": "p", "prompt_file": "prompts/p.md"})
    _bad({**entry, "to": ""})


@pytest.mark.parametrize("extra", [
    {"job": "quarterly-accounting:quarterly-check"}, {"task": "t"}, {"context": "c"},
    {"clearance": "family"}, {"managed_by": "agent"},
], ids=["job", "task", "context", "clearance", "managed_by"])
def test_a_to_entry_refuses_job_task_context_clearance_and_managed_by(extra):
    _bad({**CRON_TO, **extra})
    if "job" in extra:
        _bad({k: v for k, v in {**CRON_TO, **extra}.items() if k != "prompt"})


def test_a_to_entry_runs_only_on_telegram():
    _bad({**CRON_TO, "channel": "voice"})
    _bad({**INTERVAL_TO, "channel": "voice"})


def test_a_dated_entry_and_a_webhook_may_not_carry_to():
    _bad({"name": "once", "type": "date", "at": "2026-11-01T07:00:00+01:00", "one_shot": True,
          "channel": "telegram", "prompt": "p", "to": "finance"})
    _bad({"name": "w", "type": "webhook", "auth": {"mode": "static_header", "header": "X-K"},
          "to": "finance"})


def test_the_one_constructor_carries_to():
    assert reminders.spec_from_entry(CRON_TO).to == "finance"
    assert reminders.spec_from_entry({**CRON_TO, "to": None}).to == ""
    plain = reminders.spec_from_entry({"name": "p", "type": "cron", "schedule": "* * * * *",
                                       "channel": "telegram", "prompt": "hi"})
    assert plain.to == ""


def test_the_typed_surface_offers_to():
    assert "to" in tools_mod._TRIGGER_ENTRY_FIELDS
    assert "managed_by" not in tools_mod._TRIGGER_ENTRY_FIELDS


def _with_chats(monkeypatch):
    """The loaded agents: the resident on telegram, a specialist with a chat of its own,
    and a specialist without one."""
    from types import SimpleNamespace
    from config import OwnChatConfig

    def cfg(role, name, kind, *, channels=(), own_chat=None):
        return SimpleNamespace(role=role, kind=kind, channels=list(channels), own_chat=own_chat,
                               delegates=[], character=SimpleNamespace(name=name))
    monkeypatch.setattr(tools_mod, "_agent_role_map", {
        "butler": cfg("butler", "Tina", "resident", channels=["telegram"]),
        "finance": cfg("finance", "Alex", "specialist",
                       own_chat=OwnChatConfig(short_description="s", description="d")),
        "browser": cfg("browser", "Fido", "specialist"),
    }, raising=False)


def _bytes(runtime) -> bytes:
    import os
    with open(os.path.join(runtime.agents_dir, "butler", "triggers.yaml"), "rb") as fh:
        return fh.read()


async def test_the_upsert_refuses_a_to_shape_the_schema_refuses_and_writes_nothing(
        runtime, configurator_origin, monkeypatch):
    _with_chats(monkeypatch)
    _write(runtime, [HEARTBEAT])
    before = _bytes(runtime)
    for wrong in ({"channel": "voice"}, {"clearance": "family"}, {"type": "date",
                  "at": "2099-01-01T09:00:00+01:00", "one_shot": True}):
        out = _payload(await tools_mod.config_trigger_upsert.handler(
            {"role": "butler", **CRON_TO, **wrong}))
        assert out["status"] == "error" and out["kind"] == "trigger_write_refused", out
        assert _bytes(runtime) == before


async def test_the_upsert_refuses_a_to_role_without_a_chat_and_names_those_with_one(
        runtime, configurator_origin, monkeypatch):
    _with_chats(monkeypatch)
    _write(runtime, [HEARTBEAT])
    before = _bytes(runtime)
    for to in ("browser", "tax"):
        out = _payload(await tools_mod.config_trigger_upsert.handler(
            {"role": "butler", **CRON_TO, "to": to}))
        assert out == {"status": "error", "kind": "to_has_no_chat",
                       "message": "A schedule can be addressed to: butler, finance."}
        assert _bytes(runtime) == before


async def test_the_upsert_ok_for_a_to_entry_names_the_agent(runtime, configurator_origin,
                                                           monkeypatch):
    _with_chats(monkeypatch)
    _write(runtime, [HEARTBEAT])
    out = _payload(await tools_mod.config_trigger_upsert.handler({"role": "butler", **CRON_TO}))
    assert out["status"] == "ok" and out["outcome"] == "added"
    assert out["message"].endswith(
        ". Each fire writes the request into Alex's own chat session. "
        "Alex posts only when there is something to tell.")
    assert "config_git_commit, which reloads the role's triggers" in out["message"]
    written = [t for t in _read(runtime)["triggers"] if t["name"] == "bank-sync"][0]
    assert written == CRON_TO


async def test_a_to_entry_replacing_a_job_entry_keeps_the_others_in_order(
        runtime, configurator_origin, monkeypatch):
    _with_chats(monkeypatch)
    job = {**CRON_JOB, "name": "bank-sync"}
    other = {"name": "evening", "type": "cron", "schedule": "0 19 * * *",
             "channel": "telegram", "prompt": "e"}
    _write(runtime, [HEARTBEAT, job, other])
    out = _payload(await tools_mod.config_trigger_upsert.handler(
        {"role": "butler", **CRON_TO, "managed_by": "agent"}))
    assert out["status"] == "ok" and out["outcome"] == "replaced"
    doc = _read(runtime)
    assert [t["name"] for t in doc["triggers"]] == ["heartbeat", "bank-sync", "evening"]
    assert doc["triggers"][0] == HEARTBEAT and doc["triggers"][2] == other
    assert doc["triggers"][1] == CRON_TO            # the operator's: no managed_by, no job


# --- the typed upsert refuses what the resident cannot start and what the launcher would refuse ---

from test_config_trigger_tools import runtime, _payload, _read, _write, HEARTBEAT  # noqa: F401,E402


async def test_the_upsert_refuses_an_unstartable_job_and_a_non_telegram_channel_before_writing(runtime, configurator_origin, monkeypatch):
    import background_jobs
    _write(runtime, [HEARTBEAT])
    monkeypatch.setattr(tools_mod, "_agent_role_map", {"butler": type("C", (), {"delegates": []})()}, raising=False)
    monkeypatch.setattr(background_jobs, "find_job_host", lambda job, caller, delegates: None)
    monkeypatch.setattr(background_jobs, "startable_jobs", lambda caller, delegates: [])
    out = _payload(await tools_mod.config_trigger_upsert.handler({"role": "butler", **CRON_JOB}))
    assert out["status"] == "error" and out["kind"] == "job_not_declared"
    assert [t["name"] for t in _read(runtime)["triggers"]] == ["heartbeat"]           # nothing written
    monkeypatch.setattr(background_jobs, "find_job_host", lambda job, caller, delegates: _host("resident", "butler"))
    out = _payload(await tools_mod.config_trigger_upsert.handler({"role": "butler", **CRON_JOB, "channel": "voice"}))
    assert out["status"] == "error" and out["kind"] == "job_needs_text_channel"
    assert [t["name"] for t in _read(runtime)["triggers"]] == ["heartbeat"]


def _host(kind, role):
    from types import SimpleNamespace
    return SimpleNamespace(kind=kind, role=role)


async def test_the_upsert_writes_a_startable_telegram_job_entry(runtime, configurator_origin, monkeypatch):
    import background_jobs
    _write(runtime, [HEARTBEAT])
    monkeypatch.setattr(tools_mod, "_agent_role_map", {"butler": type("C", (), {"delegates": []})()}, raising=False)
    monkeypatch.setattr(background_jobs, "find_job_host", lambda job, caller, delegates: _host("resident", "butler"))
    out = _payload(await tools_mod.config_trigger_upsert.handler({"role": "butler", **CRON_JOB}))
    assert out["status"] == "ok"
    written = [t for t in _read(runtime)["triggers"] if t["name"] == "quarterly-check"][0]
    assert written["job"] == "quarterly-accounting:quarterly-check" and written["task"] == "Run the weekly check."


async def test_the_upsert_ok_names_a_delegate_host_and_says_the_resident_needs_no_assignment(runtime, configurator_origin, monkeypatch):
    """#1437: the configurator read a working delegate-hosted job trigger as one that
    'will not run' and proposed assigning the plugin to the resident. The ok result
    names where the job starts, and for a delegate host that the resident needs no
    assignment of the plugin."""
    import background_jobs
    _write(runtime, [HEARTBEAT])
    seen = {}

    def find(job, caller, delegates):
        seen["delegates"] = list(delegates)
        return _host("specialist", "finance")
    monkeypatch.setattr(tools_mod, "_agent_role_map",
                        {"butler": type("C", (), {"delegates": [type("D", (), {"agent": "finance"})()]})()},
                        raising=False)
    monkeypatch.setattr(background_jobs, "find_job_host", find)
    out = _payload(await tools_mod.config_trigger_upsert.handler({"role": "butler", **CRON_JOB}))
    assert out["status"] == "ok" and out["job_host"] == "specialist:finance"
    assert seen["delegates"] == ["finance"]
    assert "startable now, on specialist:finance" in out["message"]
    assert "Each fire resolves the host again" in out["message"]
    assert "butler needs no assignment of that plugin" in out["message"]
    assert "config_git_commit, which reloads the role's triggers" in out["message"]


async def test_the_upsert_ok_names_a_resident_host_through_its_own_assignment(runtime, configurator_origin, monkeypatch):
    import background_jobs
    _write(runtime, [HEARTBEAT])
    monkeypatch.setattr(tools_mod, "_agent_role_map", {"butler": type("C", (), {"delegates": []})()}, raising=False)
    monkeypatch.setattr(background_jobs, "find_job_host", lambda job, caller, delegates: _host("resident", "butler"))
    out = _payload(await tools_mod.config_trigger_upsert.handler({"role": "butler", **CRON_JOB}))
    assert out["status"] == "ok" and out["job_host"] == "resident:butler"
    assert "butler itself, through its own assignment of that plugin" in out["message"]
    assert "needs no assignment" not in out["message"]


async def test_a_prompt_entry_ok_carries_no_job_host(runtime, configurator_origin):
    _write(runtime, [HEARTBEAT])
    out = _payload(await tools_mod.config_trigger_upsert.handler(
        {"role": "butler", "name": "p", "type": "cron", "schedule": "0 7 * * 1",
         "channel": "telegram", "prompt": "hello"}))
    assert out["status"] == "ok" and "job_host" not in out
    assert "startable" not in out["message"]


def test_the_loader_builds_a_job_entry_without_resolving_any_prose(tmp_path):
    import agent_loader
    specs = agent_loader._build_triggers({"triggers": [CRON_JOB, {"name": "p", "type": "cron", "schedule": "* * * * *",
                                                                  "channel": "telegram", "prompt": "hi"}]},
                                         agent_dir=str(tmp_path))
    assert [s.job for s in specs] == ["quarterly-accounting:quarterly-check", ""]
    assert specs[0].prompt == "" and specs[1].prompt == "hi"
