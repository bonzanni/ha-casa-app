"""Delegations keep the bot they belong to.

Telegram numbers messages per bot, and two bots' private chats with the
operator share the chat id. So every stored origin keeps its route
(``_tg_bot``). The store round-trips its routes through a reload, and its
loader refuses, loudly and without crashing, an entry that does not name its
bot.

REAL ``JobRegistry`` on tmp files.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace

import pytest

from channels.tg_address import CASA, TgAddress

pytestmark = [pytest.mark.unit]

CASA_BOT = 111
FINANCE_BOT = 222
CHAT = 100


# ---------------------------------------------------------------------------
# Delegation rows (jobs.json) and the one rebuilder
# ---------------------------------------------------------------------------

def _voice_job(**changes):
    from job_registry import DeliveryState, ExecutionState, VoiceJob
    from personality_types import SpeakerProvenance
    from task_model import Requester
    system = SpeakerProvenance(speaker_kind="system")
    base = VoiceJob(
        id="job-1", parent_job_id=None,
        creating_speaker=system, executing_speaker=system,
        creating_role="assistant", specialist_role="finance",
        specialist_display_name="Finance",
        creator_peer="telegram", creator_user_id="100",
        scope_id=str(CHAT), origin_route_id="cid-1", origin_device_id=None,
        task="what is my balance", context="",
        created_at=100.0, started_at=101.0, terminal_at=None,
        expires_at=None, execution_state=ExecutionState.RUNNING,
        delivery_state=DeliveryState.NONE,
        result=None, failure=None, awaiting_input=False,
        continuable_until=None, delivery_sequence=0,
        delivery_attempt_id=None, lease_until=None, cancel_pending=False,
        route={"_tg_bot": CASA_BOT},
        executor="finance",
        requester=Requester("assistant", {"_tg_bot": CASA_BOT}),
        delivery=TgAddress(CASA_BOT, CHAT),
    )
    return replace(base, **changes)


async def _jobs(tmp_path, *jobs):
    from job_registry import JobRegistry
    registry = JobRegistry(tmp_path / "jobs.json", clock=lambda: 200.0)
    await registry.load()
    for job in jobs:
        await registry.create(job)
    return registry


async def _jobs_reloaded(tmp_path):
    from job_registry import JobRegistry
    registry = JobRegistry(tmp_path / "jobs.json", clock=lambda: 200.0)
    await registry.load()
    return registry


class TestDelegationRoute:
    @pytest.mark.parametrize("route", [CASA_BOT, FINANCE_BOT, CASA])
    async def test_the_route_round_trips_through_jobs_json(self, tmp_path, route):
        await _jobs(tmp_path, _voice_job(route={"_tg_bot": route}))
        rows = json.loads((tmp_path / "jobs.json").read_text())
        assert rows[0]["route"] == {"_tg_bot": route}
        again = await _jobs_reloaded(tmp_path)
        assert again.get("job-1").route == {"_tg_bot": route}

    @pytest.mark.parametrize("bad", ["missing-route", "missing-key", None, "x",
                                     0, True])
    async def test_a_telegram_row_without_a_valid_route_is_refused(
            self, tmp_path, caplog, bad):
        await _jobs(tmp_path, _voice_job(),
                    _voice_job(id="job-2", delivery_sequence=1))
        rows = json.loads((tmp_path / "jobs.json").read_text())
        for row in rows:
            if row["id"] == "job-1":
                if bad == "missing-route":
                    del row["route"]
                elif bad == "missing-key":
                    row["route"] = {}
                else:
                    row["route"] = {"_tg_bot": bad}
        (tmp_path / "jobs.json").write_text(json.dumps(rows))
        with caplog.at_level(logging.ERROR, logger="job_registry"):
            again = await _jobs_reloaded(tmp_path)
        assert again.get("job-1") is None
        assert again.get("job-2") is not None
        assert any("job-1" in r.getMessage() and r.levelname == "ERROR"
                   for r in caplog.records)

    async def test_a_voice_row_needs_no_route(self, tmp_path):
        await _jobs(tmp_path, _voice_job(creator_peer="voice_speaker", route={}))
        again = await _jobs_reloaded(tmp_path)
        assert again.get("job-1").route == {}

    async def test_register_delegation_stores_the_creating_turns_route(
            self, tmp_path):
        from job_registry import JobRegistry
        from specialist_registry import DelegationRecord, SpecialistRegistry
        reg = SpecialistRegistry(
            str(tmp_path / "specialists"),
            job_registry=JobRegistry(tmp_path / "jobs.json"))
        await reg.register_delegation(DelegationRecord(
            id="d-1", agent="finance", started_at=1.0,
            origin={"role": "assistant", "channel": "telegram",
                    "chat_id": "100", "cid": "c", "_tg_bot": CASA,
                    "user_text": "x"}))
        assert reg.job_registry.get("d-1").route == {"_tg_bot": CASA}
        rows = json.loads((tmp_path / "jobs.json").read_text())
        assert rows[0]["route"] == {"_tg_bot": CASA}


class TestOriginFromJob:
    def test_it_carries_the_stored_route_not_the_roles_binding(self, two_endpoints):
        """The row says 111; the creating role is bound to 222 now. The
        rebuilt origin still routes through 111."""
        from specialist_registry import origin_from_job
        job = _voice_job(creating_role="finance",
                         route={"_tg_bot": CASA_BOT})
        assert two_endpoints.transport.route_for("finance") == FINANCE_BOT
        origin = origin_from_job(job)
        assert origin["_tg_bot"] == CASA_BOT
        assert two_endpoints.transport.endpoint_for_route(
            origin, site="test") is two_endpoints.casa

    def test_a_casa_route_is_returned_unchanged(self, two_endpoints):
        from specialist_registry import origin_from_job
        origin = origin_from_job(_voice_job(route={"_tg_bot": CASA}))
        assert origin["_tg_bot"] == CASA
        assert two_endpoints.transport.endpoint_for_route(
            origin, site="test") is two_endpoints.casa

    def test_it_is_the_union_of_both_former_rebuilders(self):
        from specialist_registry import origin_from_job
        job = _voice_job(origin_route_id=None, origin_device_id="dev",
                         scheduled_delivery=True, output_note="a note")
        assert origin_from_job(job) == {
            "role": "assistant", "channel": "telegram", "chat_id": "100",
            "cid": "-", "device_id": "dev", "user_id": "100",
            "user_text": "what is my balance", "_scheduled_delivery": True,
            "_inherited_note": "a note", "_tg_bot": CASA_BOT,
        }

    def test_a_routeless_row_rebuilds_a_routeless_origin(self):
        from specialist_registry import origin_from_job
        origin = origin_from_job(_voice_job(creator_peer="voice_speaker",
                                            route={}))
        assert "_tg_bot" not in origin


from two_endpoints import two_endpoints  # noqa: E402,F401  (fixture)
