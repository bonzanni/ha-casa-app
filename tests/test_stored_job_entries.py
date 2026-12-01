"""A stored trigger entry that names a background job is skipped, never run.

Background jobs no longer exist, and a schedule for another agent names it
with ``to``. A resident's ``triggers.yaml`` written before that change can
still hold an entry carrying ``job`` (with ``task`` and ``context``), written
by the configurator or by hand. The trigger schema no longer has those keys,
so such an entry would fail validation; instead every reader leaves it out:

* the resident loader builds its triggers without it, and says once per entry
  that it was skipped;
* the reminder sweep, which reads the file itself, selects neither a
  recurring nor a dated entry that carries one;
* the pre-commit walk and ``config_sync`` accept the document as it is.

Nothing that reads the file rewrites it, and a writer that re-emits the whole
document (``set_reminder``, ``config_trigger_upsert`` on another name) keeps
the skipped entries as they were. The configurator's typed writer refuses a
call that names a job before anything is written.
"""
from __future__ import annotations

import json
import logging
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from aiohttp import web

import reminders

try:
    from tests.test_agent_loader import (
        _policies_file, _seed_remaining_residents, _seed_resident,
    )
except ImportError:
    from test_agent_loader import (
        _policies_file, _seed_remaining_residents, _seed_resident,
    )

CEST = timezone(timedelta(hours=2))
NOW = datetime(2026, 8, 3, 12, 0, tzinfo=CEST)
OVERDUE = "2026-08-03T08:00:00+02:00"
FUTURE = "2099-08-03T08:00:00+02:00"

GONE = ("Background jobs no longer exist. A schedule for another agent "
        "names it with `to`.")

MORNING = {"name": "morning", "type": "cron", "schedule": "0 7 * * *",
           "channel": "telegram", "prompt": "Brief me."}
# the configurator's: a scheduled start of a plugin job
BANK_SYNC = {"name": "bank-sync", "type": "cron", "schedule": "0 7 * * *",
             "channel": "telegram", "job": "bank-feed:daily-sync",
             "task": "Run the daily sync.", "context": "All accounts."}
# one marked as the resident's own, as a hand edit could leave it
OWN_SYNC = {"name": "reminder-sync0001", "type": "interval", "minutes": 60,
            "channel": "telegram", "job": "bank-feed:daily-sync",
            "managed_by": "agent"}


def _write_triggers(path: Path, entries, version: int = 2) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"schema_version": version,
                                    "triggers": list(entries)},
                                   sort_keys=False), encoding="utf-8")
    return path.read_bytes()


def _entries(path: Path) -> list:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["triggers"]


def _load(agent_dir: Path, tmp_path: Path):
    from agent_loader import load_agent_from_dir
    from policies import load_policies
    policies = load_policies(str(_policies_file(tmp_path / "policies")))
    return load_agent_from_dir(str(agent_dir), policies=policies)


def _payload(result) -> dict:
    return json.loads(result["content"][0]["text"])


@pytest.fixture
def writers(tmp_path, monkeypatch, request):
    """The assistant's trigger file with the two job entries between the
    operator's prompt entry and nothing else, and the runtime both writers
    (``set_reminder``, ``config_trigger_upsert``) run against."""
    import agent as agent_mod
    from timekeeping import resolve_tz
    from tools import init_tools
    from trigger_registry import TriggerRegistry

    monkeypatch.setenv("CASA_TZ", "Europe/Amsterdam")
    resolve_tz.cache_clear()
    request.addfinalizer(resolve_tz.cache_clear)

    agents_dir = tmp_path / "agents"
    path = agents_dir / "assistant" / "triggers.yaml"
    _write_triggers(path, [MORNING, BANK_SYNC, OWN_SYNC])

    scheduler = MagicMock()
    bus = MagicMock()
    registry = TriggerRegistry(scheduler=scheduler, app=web.Application(), bus=bus)
    runtime = types.SimpleNamespace(
        agents_dir=str(agents_dir), bus=bus, trigger_registry=registry,
        role_configs={"assistant": types.SimpleNamespace(
            role="assistant", channels=["telegram"])},
    )
    init_tools(channel_manager=MagicMock(), bus=bus,
               specialist_registry=MagicMock(), mcp_registry=MagicMock(),
               trigger_registry=registry, runtime=runtime)
    monkeypatch.setattr(agent_mod, "active_runtime", runtime, raising=False)
    return types.SimpleNamespace(path=path, runtime=runtime, scheduler=scheduler)


def _as(role: str):
    """Bind *role*'s turn for the length of a ``with`` block."""
    import contextlib

    import agent as agent_mod
    from output_boundary_testing import with_scope

    @contextlib.contextmanager
    def bound():
        token = agent_mod.origin_var.set(
            with_scope({"role": role, "channel": "telegram"}))
        try:
            yield
        finally:
            agent_mod.origin_var.reset(token)
    return bound()


async def _upsert(args: dict) -> dict:
    from tools import config_trigger_upsert
    with _as("configurator"):
        return _payload(await config_trigger_upsert.handler(args))


# --- the loader -------------------------------------------------------------


async def test_a_stored_entry_that_names_a_job_is_skipped_with_one_warning(
        tmp_path, caplog):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from trigger_registry import TriggerRegistry

    agent_dir = _seed_resident(tmp_path / "agents", "assistant")
    _write_triggers(agent_dir / "triggers.yaml", [MORNING, BANK_SYNC, OWN_SYNC])

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        cfg = _load(agent_dir, tmp_path)
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]

    assert [t.name for t in cfg.triggers] == ["morning"]
    assert len(warnings) == 2, warnings
    for name, said in zip(("bank-sync", "reminder-sync0001"), warnings):
        assert name in said and "configurator" in said

    sched = AsyncIOScheduler(timezone=timezone.utc)
    sched.start(paused=True)
    bus = MagicMock()
    bus.send = AsyncMock()
    try:
        registry = TriggerRegistry(scheduler=sched, app=web.Application(), bus=bus)
        registry.register_agent("assistant", cfg.triggers, cfg.channels)
        runtime = types.SimpleNamespace(
            agents_dir=str(tmp_path / "agents"), bus=bus,
            trigger_registry=registry, role_configs={"assistant": cfg})
        await reminders.sweep_reminders(runtime, NOW)
        ids = [job.id for job in sched.get_jobs()]
    finally:
        sched.shutdown(wait=False)

    assert ids == ["assistant:morning"]
    bus.send.assert_not_awaited()


# --- the reminder sweep ------------------------------------------------------


def test_the_sweeps_two_selections_leave_job_entries_out(tmp_path):
    weekly = {"name": "reminder-weekly01", "type": "cron", "schedule": "0 7 * * 1",
              "channel": "telegram", "prompt": "Gym.", "managed_by": "agent"}
    due = {"name": "reminder-due00001", "type": "date", "at": OVERDUE,
           "one_shot": True, "channel": "telegram", "prompt": "Bins.",
           "managed_by": "agent"}
    due_job = {"name": "reminder-duejob01", "type": "date", "at": OVERDUE,
               "one_shot": True, "channel": "telegram",
               "job": "bank-feed:daily-sync", "managed_by": "agent"}
    path = tmp_path / "triggers.yaml"
    _write_triggers(path, [weekly, OWN_SYNC, due, due_job])

    assert [e["name"] for e in reminders.agent_entries(str(path))] == [
        "reminder-weekly01", "reminder-due00001"]
    assert [e["name"] for e in reminders.past_due(str(path), NOW)] == [
        "reminder-due00001"]


# --- reading and writing the file --------------------------------------------


async def test_reading_never_rewrites_the_file(tmp_path, writers):
    import agent_loader
    import config_sync
    try:
        from tests.test_config_sync_entry_merge import _FakeGit
    except ImportError:
        from test_config_sync_entry_merge import _FakeGit

    live = tmp_path / "live"
    agent_dir = _seed_resident(live / "agents", "assistant")
    _seed_remaining_residents(live)
    _policies_file(live / "policies")
    rel = "agents/assistant/triggers.yaml"
    for tree in ("defaults", "baseline"):
        _write_triggers(tmp_path / tree / rel, [MORNING])
    before = _write_triggers(agent_dir / "triggers.yaml",
                             [MORNING, BANK_SYNC, OWN_SYNC])

    _load(agent_dir, tmp_path)
    assert config_sync._make_validator(live)(rel) is None
    assert config_sync._make_text_validator(live)(rel, before.decode()) is None
    config_sync.reconcile(
        defaults_dir=tmp_path / "defaults", config_dir=live,
        baseline_dir=tmp_path / "baseline", image_version="v", git=_FakeGit(),
        validate=config_sync._make_validator(live),
        validate_repo=lambda: agent_loader.validate_config_repo(str(live)),
        validate_text=config_sync._make_text_validator(live))
    assert agent_loader.validate_config_repo(str(live)) == []
    writers.runtime.agents_dir = str(live / "agents")
    writers.runtime.role_configs["assistant"] = types.SimpleNamespace(
        role="assistant", channels=["telegram"])
    await reminders.sweep_reminders(writers.runtime, NOW)
    refused = await _upsert({**BANK_SYNC, "role": "assistant", "prompt": "Sync."})
    assert refused["kind"] == "jobs_are_gone"

    assert (agent_dir / "triggers.yaml").read_bytes() == before


async def test_an_unrelated_write_keeps_the_skipped_entries(writers):
    from tools import set_reminder

    with _as("assistant"):
        set_out = _payload(await set_reminder.handler({"at": FUTURE, "text": "Bins."}))
    assert set_out["status"] == "ok", set_out
    upsert_out = await _upsert({"role": "assistant", "name": "evening", "type": "cron",
                                "schedule": "0 19 * * *", "channel": "telegram",
                                "prompt": "Wrap up."})
    assert upsert_out["status"] == "ok", upsert_out

    entries = _entries(writers.path)
    assert [e["name"] for e in entries] == [
        "morning", "bank-sync", "reminder-sync0001", set_out["name"], "evening"]
    assert entries[1] == BANK_SYNC and entries[2] == OWN_SYNC


@pytest.mark.parametrize("key", ["job", "task", "context"])
async def test_a_call_that_names_a_job_is_refused_before_anything_is_written(
        writers, key):
    before = writers.path.read_bytes()
    args = {"role": "assistant", "name": "bank-sync", "type": "cron",
            "schedule": "0 7 * * *", "channel": "telegram",
            "prompt": "Run the daily sync.", key: BANK_SYNC[key]}

    assert await _upsert(args) == {"status": "error", "kind": "jobs_are_gone",
                                   "message": GONE}
    assert writers.path.read_bytes() == before
