"""S1b: a job may require a specialist host; one live job per plugin manifest name.

The claim (``background_jobs.claim_job_start``) against a real engagement
registry; the declaration and listing against the real plugin registry.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
from types import SimpleNamespace

import pytest

import background_jobs as jobs
import plugin_registry
from engagement_registry import EngagementRegistry
from plugin_fixtures import entry, mk_artifact, mk_registry
from plugin_store import METADATA_FILENAME, StoreError, manifest_jobs
from test_background_jobs_declaration import _job

# The real functions.
FIND = jobs.find_job_host
LIST = jobs.startable_jobs


_ABSENT = object()


def _jobs(host=_ABSENT, names=("classify",)):
    out = []
    for name in names:
        job = _job(name=name)
        if host is not _ABSENT:
            job["host"] = host
        out.append(job)
    return out


def _artifact(tmp_path, e, decls=None, *, manifest_name=None):
    extra = {"casa": {"jobs": decls}} if decls else None
    root = mk_artifact(tmp_path / "store", e["name"], e["artifact_id"],
                       manifest_name=manifest_name, extra_manifest=extra,
                       revision=e["source"]["revision"],
                       extra_files={"skills/classify/SKILL.md": "fixture"})
    if manifest_name is not None:
        meta = json.loads((root / METADATA_FILENAME).read_text())
        meta["manifest_name"] = manifest_name
        (root / METADATA_FILENAME).write_text(json.dumps(meta))
    return root


def _load(tmp_path, entries):
    plugin_registry.reload_snapshot(registry_path=mk_registry(tmp_path, entries),
                                    store_root=tmp_path / "store")


# ---------------------------------------------------------------------------
# Declaration (red case 5)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["resident", 1, None, True, "Specialist", ""])
def test_host_other_than_specialist_is_jobs_invalid(value):
    with pytest.raises(StoreError) as exc:
        manifest_jobs({"name": "ledger", "casa": {"jobs": _jobs(host=value)}})
    assert exc.value.reason_code == "jobs_invalid"
    assert "host" in str(exc.value)


def test_host_specialist_is_accepted_and_absence_is_unchanged():
    assert manifest_jobs({"name": "ledger", "casa": {"jobs": _jobs("specialist")}})[0]["host"] == "specialist"
    assert "host" not in manifest_jobs({"name": "ledger", "casa": {"jobs": _jobs()}})[0]


# ---------------------------------------------------------------------------
# Listing (red cases 1 and 2)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("host", ["specialist", None])
def test_specialist_job_is_hosted_by_the_delegate_not_the_resident(tmp_path, monkeypatch, host):
    monkeypatch.setattr(plugin_registry, "_snapshot", None)
    e = entry("ledger", ["resident:assistant", "specialist:finance"])
    _artifact(tmp_path, e, _jobs(host) if host else _jobs())
    _load(tmp_path, [e])
    found = FIND("ledger:classify", "assistant", ["finance"])
    listed = LIST("assistant", ["finance"])
    assert [(h.kind, h.role, h.decl.qualified_name) for h in listed] == [
        ("specialist", "finance", "ledger:classify") if host
        else ("resident", "assistant", "ledger:classify")]
    assert (found.kind, found.role) == (("specialist", "finance") if host else ("resident", "assistant"))
    assert found.decl.host == host


# ---------------------------------------------------------------------------
# #1173: a job whose strict terminal write is pending still occupies its
# plugin and manifest name (INV-BGJOB-006)
# ---------------------------------------------------------------------------

_LEDGER_JOB = {"name": "ledger:classify", "title": "Classify"}


def _ledger_host(kind, role, installed, name="scan"):
    decl = jobs.JobDecl(qualified_name=f"ledger:{name}", plugin="ledger", name=name,
                        skill=f"ledger:{name}", title=name.title(), summary=None)
    return jobs.JobHost(kind=kind, role=role, decl=decl,
                        plugin=SimpleNamespace(name=installed))


def _live_ledger_jobs(reg):
    return sum(1 for r in reg.active_and_idle()
               if jobs.job_manifest_name((r.origin.get("job") or {}).get("name")) == "ledger")


async def _specialist_ledger_job(tmp_path, limiter, prior):
    """A live specialist-hosted `finance.ledger` job holding its role's permit."""
    reg = EngagementRegistry(tombstone_path=str(tmp_path / "engagements.json"))
    rec = await reg.create("specialist", "finance", "in_casa", "classify",
                           {"job": dict(_LEDGER_JOB),
                            "plugin_job": {"plugin": "finance.ledger"}})
    rec.permit = limiter.try_acquire("finance:engagement")
    assert rec.permit is not None
    if prior == "idle":
        await reg.mark_idle(rec.id)
    assert rec.status == prior
    return reg, rec


# Every contender's permit scope differs from the record's `finance:engagement`,
# so the held permit refuses none of them: only the job guard can.
_CONTENDERS = [("resident", "assistant", "finance.ledger"),
               ("resident", "assistant", "ledger"),
               ("specialist", "backup", "finance.ledger"),
               ("specialist", "backup", "ledger")]


@pytest.mark.parametrize("contender", _CONTENDERS, ids=lambda c: f"{c[0]}-{c[2]}")
@pytest.mark.parametrize("outcome", ["completed", "cancelled", "error"])
@pytest.mark.parametrize("prior", ["active", "idle"])
async def test_a_start_during_a_pending_strict_terminal_write_is_refused(
        tmp_path, monkeypatch, prior, outcome, contender):
    """A start that lands while the job's strict terminal write is pending is
    refused `job_busy`; the write then fails, the record rolls back to live,
    and exactly one live job carries the manifest name. At the base the start
    was admitted and, carried through its create, left two."""
    from specialist_limits import SpecialistLimiter

    limiter = SpecialistLimiter(2)
    reg, rec = await _specialist_ledger_job(tmp_path, limiter, prior)
    host = _ledger_host(*contender)
    plugin = jobs.host_plugin_name(host)
    jobs.release_job_start(plugin)
    entered, release = threading.Event(), threading.Event()
    real_write = reg._write_tombstone

    def held_then_failed(snapshot):
        entered.set()
        release.wait(10)
        raise OSError("disk full")

    monkeypatch.setattr(reg, "_write_tombstone", held_then_failed)
    transition = asyncio.ensure_future(
        reg.try_transition_terminal(rec.id, outcome, strict=True))
    refusal, claimed_during = None, None
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        assert reg.active_and_idle() == []          # the status filter is unchanged
        refusal = jobs.claim_job_start(host, reg)
        claimed_during = plugin in jobs._pending_plugin_job_starts
        if host.kind == "resident":
            permit, busy = jobs.acquire_job_permit(host, limiter)
        else:
            permit, busy = limiter.try_acquire(f"{host.role}:engagement"), None
        assert permit is not None and busy is None  # cross-scope: not the permit's job
        permit.release()
    finally:
        release.set()
        with pytest.raises(OSError):
            await transition
        monkeypatch.setattr(reg, "_write_tombstone", real_write)
    try:
        if refusal is None:
            # What the admitted launch does next: its record commits after the
            # rollback, beside the restored one.
            await reg.create("specialist", host.role, "in_casa", "scan",
                             {"job": {"name": host.decl.qualified_name, "title": "Scan"},
                              "plugin_job": {"plugin": plugin}})
    finally:
        jobs.release_job_start(plugin)

    # One tuple, so the base shows every wrong count at once: (None, True, 2).
    assert ((refusal or {}).get("kind"), claimed_during, _live_ledger_jobs(reg)) == (
        "job_busy", False, 1)
    assert refusal["engagement_id"] == rec.id
    assert rec.status == prior
    assert plugin not in jobs._pending_plugin_job_starts


@pytest.mark.parametrize("contender", _CONTENDERS, ids=lambda c: f"{c[0]}-{c[2]}")
async def test_a_durably_ended_job_frees_its_plugin_at_once(tmp_path, contender):
    """The other half of the rule: once the strict terminal write has
    committed, the job no longer occupies anything and a start is admitted."""
    from specialist_limits import SpecialistLimiter

    limiter = SpecialistLimiter(2)
    reg, rec = await _specialist_ledger_job(tmp_path, limiter, "active")
    host = _ledger_host(*contender)
    plugin = jobs.host_plugin_name(host)
    jobs.release_job_start(plugin)
    assert await reg.try_transition_terminal(rec.id, "completed", strict=True)
    try:
        assert jobs.claim_job_start(host, reg) is None
        assert plugin in jobs._pending_plugin_job_starts
    finally:
        jobs.release_job_start(plugin)
    assert _live_ledger_jobs(reg) == 0
    assert rec.permit is None or limiter.try_acquire("finance:engagement") is not None


@pytest.mark.parametrize("write_fails", [True, False], ids=["rolled-back", "committed"])
@pytest.mark.parametrize("cancel_caller", [False, True], ids=["awaited", "caller-cancelled"])
async def test_the_pending_window_opens_at_the_commit_and_closes_when_the_write_settles(
        tmp_path, monkeypatch, write_fails, cancel_caller):
    """`job_occupants()` holds the record exactly while its strict terminal
    write is pending; `active_and_idle()` keeps its meaning throughout, and
    the window closes however the write settles — a cancelled caller
    included — so a plugin is never left occupied by a durably ended job."""
    from specialist_limits import SpecialistLimiter

    reg, rec = await _specialist_ledger_job(tmp_path, SpecialistLimiter(2), "active")
    entered, release = threading.Event(), threading.Event()
    real_write = reg._write_tombstone

    def held(snapshot):
        entered.set()
        release.wait(10)
        if write_fails:
            raise OSError("disk full")
        real_write(snapshot)

    monkeypatch.setattr(reg, "_write_tombstone", held)
    transition = asyncio.ensure_future(
        reg.try_transition_terminal(rec.id, "completed", strict=True))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        assert (len(reg.active_and_idle()), [r.id for r in reg.job_occupants()]) == (0, [rec.id])
        if cancel_caller:
            transition.cancel()
            await asyncio.sleep(0)
            assert [r.id for r in reg.job_occupants()] == [rec.id]
    finally:
        release.set()
        outcome = await asyncio.gather(transition, return_exceptions=True)
    if cancel_caller:
        assert isinstance(outcome[0], asyncio.CancelledError)
    elif write_fails:
        assert isinstance(outcome[0], OSError)
    else:
        assert outcome == [True]
    assert reg._terminal_pending == set()
    live = 1 if write_fails else 0
    assert (rec.status, len(reg.active_and_idle()), len(reg.job_occupants())) == (
        "active" if write_fails else "completed", live, live)


async def test_an_unrelated_plugin_starts_while_another_jobs_terminal_write_is_pending(
        tmp_path, monkeypatch):
    """The pending window occupies only the record's own plugin and manifest
    name: a job of another manifest is admitted inside it."""
    from specialist_limits import SpecialistLimiter

    reg, rec = await _specialist_ledger_job(tmp_path, SpecialistLimiter(2), "active")
    other = dataclasses.replace(
        _ledger_host("resident", "assistant", "helper"),
        decl=dataclasses.replace(_ledger_host("resident", "assistant", "helper").decl,
                                 qualified_name="helper:scan", plugin="helper"))
    jobs.release_job_start("helper")
    entered, release = threading.Event(), threading.Event()

    def held(snapshot):
        entered.set()
        release.wait(10)
        raise OSError("disk full")

    monkeypatch.setattr(reg, "_write_tombstone", held)
    transition = asyncio.ensure_future(
        reg.try_transition_terminal(rec.id, "cancelled", strict=True))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        assert len(reg.job_occupants()) == 1
        assert jobs.claim_job_start(other, reg) is None
        assert jobs.pending_plugin_job_start("helper") == ("helper:scan", "Scan")
    finally:
        jobs.release_job_start("helper")
        release.set()
        with pytest.raises(OSError):
            await transition


async def test_the_installed_plugin_check_also_counts_a_pending_terminal_write(
        tmp_path, monkeypatch):
    """The per-installed-plugin check reads the same occupants as the
    manifest check: a pending record of this installation whose job carries
    an older manifest name (the plugin was renamed while it ran) is matched
    only by its `plugin_job` marker, and still refuses."""
    from specialist_limits import SpecialistLimiter

    reg = EngagementRegistry(tombstone_path=str(tmp_path / "engagements.json"))
    rec = await reg.create("specialist", "finance", "in_casa", "classify",
                           {"job": {"name": "oldledger:classify", "title": "Classify"},
                            "plugin_job": {"plugin": "finance.ledger"}})
    rec.permit = SpecialistLimiter(2).try_acquire("finance:engagement")
    host = _ledger_host("resident", "assistant", "finance.ledger")
    jobs.release_job_start("finance.ledger")
    assert jobs.running_job_for_manifest(reg, "ledger") is None
    entered, release = threading.Event(), threading.Event()

    def held(snapshot):
        entered.set()
        release.wait(10)
        raise OSError("disk full")

    monkeypatch.setattr(reg, "_write_tombstone", held)
    transition = asyncio.ensure_future(
        reg.try_transition_terminal(rec.id, "completed", strict=True))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        refusal = jobs.claim_job_start(host, reg)
    finally:
        jobs.release_job_start("finance.ledger")
        release.set()
        with pytest.raises(OSError):
            await transition
    assert (refusal or {}).get("kind") == "job_busy"
    assert refusal["engagement_id"] == rec.id
