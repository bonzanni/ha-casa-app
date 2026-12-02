"""The scheduled entry shapes of the trigger schema beyond a plain prompt: an entry that
names whose chat session gets its request (`to`), on the schema, the one constructor and
the typed upsert."""
from __future__ import annotations

import json
import pathlib

import jsonschema
import pytest

import reminders
import tools as tools_mod
from test_config_trigger_tools import runtime, _payload, _read, _write, HEARTBEAT  # noqa: F401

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


def test_a_prompt_entry_still_carries_clearance_as_today():
    _ok({"name": "p", "type": "cron", "schedule": "0 7 * * 1", "channel": "telegram",
         "prompt": "hello", "clearance": "family"})
    _ok({"name": "v", "type": "cron", "schedule": "0 7 * * 1", "channel": "voice", "prompt": "hello"})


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
