"""#396 — point-in-time (date) triggers and one-shot self-removal."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]


def _make_bus():
    bus = MagicMock()
    bus.send = AsyncMock()
    return bus


def _make_scheduler():
    sched = MagicMock()
    sched.add_job = MagicMock()
    sched.remove_job = MagicMock()
    return sched


def _registry(scheduler=None, bus=None, on_one_shot_fired=None):
    from trigger_registry import TriggerRegistry
    return TriggerRegistry(
        scheduler=scheduler or _make_scheduler(),
        app=web.Application(),
        bus=bus or _make_bus(),
        on_one_shot_fired=on_one_shot_fired,
    )


def _future(days=1):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def _past(days=1):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _date_spec(at, name="reminder-a1b2c3", one_shot=True, managed_by=""):
    """A dated one-shot. ``managed_by`` defaults to EMPTY — i.e. the operator's.

    That default is deliberate: the reminder-looking name is a shape the schema
    lets an operator author, so a test must opt IN to agent ownership rather
    than inherit it from a name.
    """
    from config import TriggerSpec
    return TriggerSpec(name=name, type="date", at=at, one_shot=one_shot,
                       channel="telegram", prompt='Send this: "Bins."',
                       managed_by=managed_by)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


async def test_future_date_trigger_registers_as_a_date_job():
    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])

    assert sched.add_job.call_count == 1
    kwargs = sched.add_job.call_args.kwargs
    assert kwargs["trigger"] == "date"
    assert kwargs["id"] == "assistant:reminder-a1b2c3"
    assert kwargs["run_date"].tzinfo is not None


async def test_past_date_trigger_does_not_register():
    """The sweep owns overdue reminders. Registering a past date job would
    either fire instantly at boot or vanish as a misfire — and both destroy
    the 'still present, still owed' evidence the sweep relies on."""
    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    reg.register_agent("assistant", [_date_spec(_past())], ["telegram"])

    assert sched.add_job.call_count == 0


async def test_past_date_trigger_does_not_consume_the_job_id():
    """A skipped past reminder must not poison a later re-registration of the
    same name (reload paths call register_agent again)."""
    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    reg.register_agent("assistant", [_date_spec(_past())], ["telegram"])
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])

    assert sched.add_job.call_count == 1


async def test_date_trigger_requires_a_declared_channel():
    from trigger_registry import TriggerError
    reg = _registry()
    with pytest.raises(TriggerError):
        reg.register_agent("assistant", [_date_spec(_future())], ["voice"])


async def test_date_trigger_rejects_a_naive_at():
    reg = _registry()
    with pytest.raises(ValueError):
        reg.register_agent("assistant",
                           [_date_spec("2099-08-03T08:00:00")], ["telegram"])


async def test_date_trigger_rejects_an_empty_at():
    reg = _registry()
    with pytest.raises(ValueError):
        reg.register_agent("assistant", [_date_spec("")], ["telegram"])


# ---------------------------------------------------------------------------
# Firing and one-shot self-removal  (INV-TRIG-009)
# ---------------------------------------------------------------------------


async def _fire_the_only_job(sched):
    """Invoke the callable the registry handed to APScheduler."""
    fn = sched.add_job.call_args.args[0]
    await fn()


async def test_firing_an_agent_owned_one_shot_removes_job_and_entry():
    sched, bus, seen = _make_scheduler(), _make_bus(), []
    reg = _registry(scheduler=sched, bus=bus,
                    on_one_shot_fired=lambda r, n, at: seen.append((r, n, at)))
    spec = _date_spec(_future(), managed_by="agent")
    reg.register_agent("assistant", [spec], ["telegram"])

    await _fire_the_only_job(sched)

    bus.send.assert_awaited_once()
    sched.remove_job.assert_called_once_with("assistant:reminder-a1b2c3")
    assert seen == [("assistant", "reminder-a1b2c3", spec.at)]


async def test_firing_an_operators_one_shot_removes_job_and_entry(tmp_path):
    import reminders
    import yaml

    spec = _date_spec(_future(), name="bins")
    path = tmp_path / "assistant" / "triggers.yaml"
    path.parent.mkdir()
    entry = dict(name=spec.name, type="date", one_shot=True, at=spec.at,
                 channel=spec.channel, prompt=spec.prompt)
    path.write_text(yaml.safe_dump({"schema_version": 1, "triggers": [entry]}))

    async def remove(role, name, at):
        await reminders.remove_fired_one_shot(str(tmp_path), role, name, at)

    sched, bus = _make_scheduler(), _make_bus()
    reg = _registry(scheduler=sched, bus=bus, on_one_shot_fired=remove)
    reg.register_agent("assistant", [spec], ["telegram"])

    await _fire_the_only_job(sched)

    bus.send.assert_awaited_once()
    sched.remove_job.assert_called_once_with("assistant:bins")
    assert yaml.safe_load(path.read_text()) == {"schema_version": 1, "triggers": []}


async def test_firing_a_one_shot_frees_its_job_id():
    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])
    await _fire_the_only_job(sched)

    # Re-registering the same name must not trip the duplicate-id guard.
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])
    assert sched.add_job.call_count == 2


async def test_a_recurring_trigger_never_invokes_the_remover():
    from config import TriggerSpec
    sched, seen = _make_scheduler(), []
    reg = _registry(scheduler=sched,
                    on_one_shot_fired=lambda r, n, at: seen.append((r, n, at)))
    reg.register_agent("assistant", [TriggerSpec(
        name="reminder-rec333", type="cron", schedule="0 7 * * thu",
        one_shot=False, channel="telegram", prompt="x")], ["telegram"])

    await _fire_the_only_job(sched)

    assert seen == []
    sched.remove_job.assert_not_called()


async def test_a_failing_remover_does_not_break_delivery(tmp_path, monkeypatch, caplog):
    import reminders

    path = tmp_path / "triggers.yaml"
    at = _future()
    original = f"triggers: [{{name: bins, type: date, one_shot: true, at: '{at}'}}]"
    path.write_text(original)
    monkeypatch.setattr(reminders, "atomic_write_text", MagicMock(side_effect=OSError("disk full")))

    def remove(role, name, at):
        bus.send.assert_awaited_once()
        reminders.remove_entry(str(path), name, fired_one_shot=True, fired_at=at)

    sched, bus = _make_scheduler(), _make_bus()
    reg = _registry(scheduler=sched, bus=bus, on_one_shot_fired=remove)
    reg.register_agent("assistant", [_date_spec(at, name="bins")], ["telegram"])

    await _fire_the_only_job(sched)

    sched.remove_job.assert_called_once_with("assistant:bins")
    assert path.read_text() == original
    assert ("trigger_registry", logging.WARNING,
            "one-shot cleanup failed for assistant:bins") in caplog.record_tuples
    assert "OSError: disk full" in caplog.text


async def test_one_shot_works_without_a_remover_configured():
    """Default None keeps every pre-existing construction site working."""
    sched, bus = _make_scheduler(), _make_bus()
    reg = _registry(scheduler=sched, bus=bus)
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])

    await _fire_the_only_job(sched)

    bus.send.assert_awaited_once()


# ---------------------------------------------------------------------------
# remove_job_for  (used by cancel_reminder)
# ---------------------------------------------------------------------------


async def test_remove_job_for_drops_a_live_job():
    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])

    assert reg.remove_job_for("assistant", "reminder-a1b2c3") is True
    sched.remove_job.assert_called_once_with("assistant:reminder-a1b2c3")

    # Freed, so the name can be reused.
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])
    assert sched.add_job.call_count == 2


async def test_remove_job_for_absent_job_is_false():
    sched = _make_scheduler()
    sched.remove_job.side_effect = Exception("no such job")
    reg = _registry(scheduler=sched)
    assert reg.remove_job_for("assistant", "reminder-nope00") is False


# ---------------------------------------------------------------------------
# get_schedule visibility — a reminder you cannot see is one you cannot cancel
# ---------------------------------------------------------------------------


async def test_date_jobs_appear_in_list_jobs_for():
    """A one-shot reminder must be listable: cancel_reminder takes the name
    get_schedule reports, so an invisible reminder is an uncancellable one."""
    from datetime import timedelta as _td

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    sched = AsyncIOScheduler(timezone=timezone.utc)
    sched.start(paused=True)
    try:
        reg = _registry(scheduler=sched)
        at = (datetime.now(timezone.utc) + _td(hours=2)).isoformat()
        reg.register_agent("assistant", [_date_spec(at)], ["telegram"])

        rows = reg.list_jobs_for(role="assistant", within_hours=24)

        assert [r.name for r in rows] == ["reminder-a1b2c3"]
        assert rows[0].type == "date"
        assert rows[0].schedule_desc
    finally:
        sched.shutdown(wait=False)


async def test_date_job_outside_the_window_is_not_listed():
    from datetime import timedelta as _td

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    sched = AsyncIOScheduler(timezone=timezone.utc)
    sched.start(paused=True)
    try:
        reg = _registry(scheduler=sched)
        at = (datetime.now(timezone.utc) + _td(days=10)).isoformat()
        reg.register_agent("assistant", [_date_spec(at)], ["telegram"])

        assert reg.list_jobs_for(role="assistant", within_hours=24) == []
    finally:
        sched.shutdown(wait=False)


async def test_recurring_reminder_passes_its_anchor_as_start_date():
    """Sol r1 #3 — the series must not fire before the first occurrence the
    user asked for."""
    from config import TriggerSpec

    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    anchor = "2099-08-20T07:00:00+02:00"
    reg.register_agent("assistant", [TriggerSpec(
        name="reminder-rec333", type="cron", schedule="0 7 * * thu",
        at=anchor, channel="telegram", prompt="x")], ["telegram"])

    kwargs = sched.add_job.call_args.kwargs
    assert kwargs["trigger"] == "cron"
    assert kwargs["day_of_week"] == "thu"
    assert kwargs["start_date"].isoformat() == anchor


async def test_operator_cron_without_an_anchor_passes_no_start_date():
    """A hand-authored trigger has no `at`; it must keep firing from now."""
    from config import TriggerSpec

    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    reg.register_agent("assistant", [TriggerSpec(
        name="morning", type="cron", schedule="0 7 * * *",
        channel="telegram", prompt="x")], ["telegram"])

    assert "start_date" not in sched.add_job.call_args.kwargs


# ---------------------------------------------------------------------------
# has_job consults the SCHEDULER, not just our bookkeeping (Terra r4 #1)
# ---------------------------------------------------------------------------


async def test_has_job_is_false_once_the_scheduler_has_dropped_it():
    """APScheduler drops a date job that overran its misfire grace period
    WITHOUT calling the job function. If has_job trusted _seen_job_ids alone
    it would claim a live job forever, the sweep would skip that reminder,
    and it would never be delivered at all."""
    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])
    assert reg.has_job("assistant", "reminder-a1b2c3") is True

    sched.get_job.return_value = None      # misfire: scheduler dropped it

    assert reg.has_job("assistant", "reminder-a1b2c3") is False


async def test_has_job_is_false_for_something_never_registered():
    reg = _registry()
    assert reg.has_job("assistant", "reminder-nope0000") is False


async def test_agent_owned_job_names_selects_by_ownership_not_name():
    """The schema permits an operator to author a `reminder-`-prefixed dated
    one-shot of their own, and their triggers share the same file now. Only
    specs RECORDING agent ownership may be listed for removal."""
    from config import TriggerSpec

    sched = _make_scheduler()
    reg = _registry(scheduler=sched)
    # From the store.
    reg.register_agent("assistant", [TriggerSpec(
        name="reminder-ours", type="cron", schedule="0 7 * * thu",
        channel="telegram", prompt="x", managed_by="agent")],
        ["telegram"])
    # Operator-authored, same name shape.
    reg.register_agent("assistant", [TriggerSpec(
        name="reminder-theirs", type="cron", schedule="0 7 * * thu",
        channel="telegram", prompt="x")], ["telegram"])
    reg.register_agent("assistant", [TriggerSpec(
        name="heartbeat", type="interval", minutes=60,
        channel="telegram", prompt="hb")], ["telegram"])
    # Another role's store entry.
    reg.register_agent("butler", [TriggerSpec(
        name="reminder-butler", type="cron", schedule="0 7 * * thu",
        channel="telegram", prompt="x", managed_by="agent")],
        ["telegram"])

    assert reg.agent_owned_job_names("assistant") == ["reminder-ours"]


async def test_has_job_stays_true_while_the_dispatch_is_in_flight():
    """APScheduler submits a date job and THEN removes it from the store, so
    for the whole duration of the dispatch the scheduler no longer reports it.
    A sweep landing in that window must not deliver the reminder a second
    time."""
    import asyncio

    sched = _make_scheduler()
    bus = _make_bus()
    seen = []

    async def _slow_send(msg):
        # Observe what the sweep would see mid-dispatch, exactly when
        # APScheduler has already dropped the job.
        sched.get_job.return_value = None
        seen.append(reg.has_job("assistant", "reminder-a1b2c3"))
        await asyncio.sleep(0)

    bus.send = _slow_send
    reg = _registry(scheduler=sched, bus=bus)
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])

    await _fire_the_only_job(sched)

    assert seen == [True], "the in-flight dispatch must still own the reminder"
    # ...and once it has finished, ownership is released.
    assert reg.has_job("assistant", "reminder-a1b2c3") is False


async def test_in_flight_is_released_even_if_the_dispatch_raises():
    sched = _make_scheduler()
    bus = _make_bus()
    bus.send = AsyncMock(side_effect=RuntimeError("bus down"))
    reg = _registry(scheduler=sched, bus=bus)
    reg.register_agent("assistant", [_date_spec(_future())], ["telegram"])

    with pytest.raises(RuntimeError):
        await _fire_the_only_job(sched)

    sched.get_job.return_value = None
    assert reg.has_job("assistant", "reminder-a1b2c3") is False


# ---------------------------------------------------------------------------
# #1648 — the hour the clock repeats in autumn
# ---------------------------------------------------------------------------


async def test_daily_reminder_in_the_repeated_hour_fires_once(monkeypatch, request):
    """On the night daylight saving time ends, 02:30 happens twice; a reminder
    for "every day at 02:30" must still arrive once that night."""
    from zoneinfo import ZoneInfo

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from config import TriggerSpec

    import reminders
    from timekeeping import resolve_tz

    rome = ZoneInfo("Europe/Rome")
    monkeypatch.setenv("CASA_TZ", "Europe/Rome")
    resolve_tz.cache_clear()
    request.addfinalizer(resolve_tz.cache_clear)
    fields = reminders.derive_schedule(
        datetime(2027, 10, 30, 2, 30, tzinfo=rome), "daily", rome)
    sched = AsyncIOScheduler(timezone=rome)
    sched.start(paused=True)
    try:
        reg = _registry(scheduler=sched)
        reg.register_agent("assistant", [TriggerSpec(
            name="reminder-dst1648", channel="telegram", prompt="x",
            managed_by="agent", **fields)], ["telegram"])
        trigger = sched.get_job("assistant:reminder-dst1648").trigger

        fires, prev = [], None
        now = datetime(2027, 10, 30, 12, 0, tzinfo=rome)
        for _ in range(3):
            prev = trigger.get_next_fire_time(prev, now)
            fires.append(prev.isoformat())
            now = prev
    finally:
        sched.shutdown(wait=False)

    assert fires == ["2027-10-31T02:30:00+02:00", "2027-11-01T02:30:00+01:00",
                     "2027-11-02T02:30:00+01:00"]
