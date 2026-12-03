"""Operator-notification tests: config-sync report → Casa's own Telegram
endpoint.

The overwrite heads-up is sent directly (deterministic operator delivery),
not through an LLM turn, and the report is marked notified only once the
notice was delivered (#1653).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import casa_core
from channels import ChannelManager, DeliveryOutcome

pytestmark = pytest.mark.unit


class _Endpoint:
    """Casa's endpoint: records each delivered notice, answers *outcome*."""
    def __init__(self, *, ready: bool = True,
                 outcome: DeliveryOutcome = DeliveryOutcome.DELIVERED) -> None:
        self.is_ready = ready
        self.outcome = outcome
        self.messages: list[str] = []

    async def send(self, text, context) -> DeliveryOutcome:
        if self.outcome is not DeliveryOutcome.NOT_DELIVERED:
            self.messages.append(text.text)
        return self.outcome


class _Transport:
    def __init__(self, endpoint) -> None:
        self._endpoint = endpoint

    def casa_endpoint(self):
        return self._endpoint

    def operator_user_id(self):
        return None


class _Manager:
    """A channel manager holding Telegram, or none when *endpoint* is None."""
    def __init__(self, endpoint=None) -> None:
        self._transport = _Transport(endpoint) if endpoint is not None else None

    def get(self, name):
        return self._transport if name == "telegram" else None


def _notified(path) -> bool:
    return bool(json.loads(Path(path).read_text()).get("notified"))


def _report(path: Path, **over) -> None:
    base = {
        "image_version": "v1.2.3", "pre_sync_sha": "abc",
        "updated": [], "deleted": [], "conflicts": [],
        "schema_forced": [], "casabak": [], "notified": False,
    }
    base.update(over)
    path.write_text(json.dumps(base), encoding="utf-8")


async def test_notify_posts_to_telegram_when_overwrites_present(tmp_path: Path) -> None:
    rp = tmp_path / "config-sync-report.json"
    _report(rp, conflicts=[{"path": "agents/butler/voice.yaml", "pre_sync_sha": "abc"}])
    ep = _Endpoint()
    await casa_core.notify_config_sync(_Manager(ep), report_path=str(rp))
    assert len(ep.messages) == 1
    assert "agents/butler/voice.yaml" in ep.messages[0]
    # report marked notified to prevent duplicate on svc restart
    assert _notified(rp)


async def test_no_notify_when_no_overwrites(tmp_path: Path) -> None:
    rp = tmp_path / "config-sync-report.json"
    _report(rp, updated=["agents/butler/voice.yaml"])  # routine only
    ep = _Endpoint()
    await casa_core.notify_config_sync(_Manager(ep), report_path=str(rp))
    assert ep.messages == []


async def test_no_notify_when_already_notified(tmp_path: Path) -> None:
    rp = tmp_path / "config-sync-report.json"
    _report(rp, conflicts=[{"path": "x", "pre_sync_sha": "y"}], notified=True)
    ep = _Endpoint()
    await casa_core.notify_config_sync(_Manager(ep), report_path=str(rp))
    assert ep.messages == []


async def test_no_notify_when_report_absent(tmp_path: Path) -> None:
    ep = _Endpoint()
    await casa_core.notify_config_sync(
        _Manager(ep), report_path=str(tmp_path / "missing.json"))
    assert ep.messages == []


async def test_without_telegram_the_notice_stays_owed(tmp_path: Path) -> None:
    # Telegram not configured: nothing is sent and nothing is marked, so the
    # operator is told at the first boot that has Telegram (as plugin health).
    rp = tmp_path / "config-sync-report.json"
    _report(rp, conflicts=[{"path": "x", "pre_sync_sha": "y"}])
    await casa_core.notify_config_sync(_Manager(None), report_path=str(rp))
    assert not _notified(rp)
    ep = _Endpoint()
    await casa_core.notify_config_sync(_Manager(ep), report_path=str(rp))
    assert len(ep.messages) == 1 and _notified(rp)


# --- #1653: marked only when delivered -------------------------------------


def _unstarted_casa_endpoint(tmp_path):
    """Casa's real Telegram endpoint as a failed first bring-up leaves it:
    registered, never started, with its reconnect supervisor."""
    from channels.telegram import TelegramChannel
    from bus import MessageBus
    cm = ChannelManager()
    transport, endpoint = casa_core._build_telegram_transport(
        token="123456789:" + "A" * 35, store_path=tmp_path / "bot.json",
        make_endpoint=TelegramChannel, chat_id="42",
        default_agent="assistant", bus=MessageBus())
    cm.register(transport)
    return cm, transport, endpoint


async def test_a_notice_telegram_could_not_take_is_sent_at_the_next_boot(
        tmp_path):
    rp = tmp_path / "config-sync-report.json"
    _report(rp, conflicts=[{"path": "agents/assistant/runtime.yaml"}])
    cm, _, endpoint = _unstarted_casa_endpoint(tmp_path)
    assert not endpoint.is_ready
    await casa_core.notify_config_sync(cm, report_path=str(rp))
    assert not _notified(rp)
    # the next boot, Telegram fine: the operator is told
    ep = _Endpoint()
    await casa_core.notify_config_sync(_Manager(ep), report_path=str(rp))
    assert len(ep.messages) == 1
    assert "agents/assistant/runtime.yaml" in ep.messages[0]
    assert _notified(rp)


async def test_a_send_telegram_refused_is_not_marked(tmp_path):
    rp = tmp_path / "config-sync-report.json"
    _report(rp, conflicts=[{"path": "x"}])
    ep = _Endpoint(outcome=DeliveryOutcome.NOT_DELIVERED)
    await casa_core.notify_config_sync(_Manager(ep), report_path=str(rp))
    assert not _notified(rp)


async def test_the_boot_notice_waits_for_telegram_to_come_up(tmp_path):
    """Boot hands the notice to the ready wait and goes on; once Casa's
    endpoint comes up the notice is delivered and only then marked."""
    rp = tmp_path / "config-sync-report.json"
    _report(rp, conflicts=[{"path": "agents/assistant/runtime.yaml"}])
    ep = _Endpoint(ready=False)
    cm = _Manager(ep)
    ready = asyncio.Event()
    casa_core._after_telegram_ready(
        ready, lambda: casa_core.notify_config_sync(cm, report_path=str(rp)),
        "config sync notice")
    for _ in range(5):
        await asyncio.sleep(0)
    assert ep.messages == [] and not _notified(rp)
    ep.is_ready = True
    ready.set()
    for _ in range(20):
        if _notified(rp):
            break
        await asyncio.sleep(0)
    assert len(ep.messages) == 1 and _notified(rp)


async def test_the_memory_outcome_line_stays_owed_until_delivered(
        tmp_path, monkeypatch):
    from memory import maintenance
    marked: list = []
    monkeypatch.setattr(maintenance, "mark_outcome_notice_sent", marked.append)
    store = object()
    _, _, endpoint = _unstarted_casa_endpoint(tmp_path)
    await casa_core._send_maintenance_line(endpoint, store, "Memory wiped.")
    assert marked == []

    class _Up:
        def __init__(self):
            self.lines = []

        async def notify_operator(self, text):
            self.lines.append(text)
            return True

    up = _Up()
    await casa_core._send_maintenance_line(up, store, "Memory wiped.")
    assert up.lines == ["Memory wiped."] and marked == [store]


# --- #398: entry-level reconcile outcomes reach the operator ---------------


def _report_398(tmp_path, **fields):
    p = tmp_path / "report.json"
    p.write_text(json.dumps({"image_version": "v0.149.0", **fields}),
                 encoding="utf-8")
    return str(p)


async def test_notifies_when_a_merge_displaced_a_local_entry(tmp_path):
    ep = _Endpoint()
    path = _report_398(tmp_path, merged=[{
        "path": "agents/assistant/triggers.yaml",
        "displaced_local": ["garbage-reminder"], "conflicted": [],
        "reinserted": [], "kept_local": [], "tracked_image": [],
        "deleted": [], "pre_sync_sha": "SHA1"}])
    await casa_core.notify_config_sync(_Manager(ep), report_path=path)
    assert ep.messages, "a displaced local entry must reach the operator"
    assert "agents/assistant/triggers.yaml" in ep.messages[0]


async def test_notifies_when_entries_were_dropped(tmp_path):
    ep = _Endpoint()
    path = _report_398(tmp_path, entries_dropped=[{
        "path": "agents/assistant/triggers.yaml", "names": ["bad"],
        "reason": "invalid against the current schema"}])
    await casa_core.notify_config_sync(_Manager(ep), report_path=path)
    assert ep.messages
    assert "agents/assistant/triggers.yaml" in ep.messages[0]


async def test_a_purely_additive_merge_does_not_notify(tmp_path):
    """The ordinary case after #398: the image's entries arrive, the
    operator's survive, nothing was lost. Alerting here would train the
    operator to ignore the alert."""
    ep = _Endpoint()
    path = _report_398(tmp_path, merged=[{
        "path": "agents/assistant/triggers.yaml",
        "displaced_local": [], "conflicted": [], "reinserted": [],
        "kept_local": ["garbage-reminder"], "tracked_image": ["heartbeat"],
        "deleted": [], "pre_sync_sha": None}])
    await casa_core.notify_config_sync(_Manager(ep), report_path=path)
    assert not ep.messages


async def test_a_path_is_listed_once_even_when_several_outcomes_name_it(tmp_path):
    ep = _Endpoint()
    rel = "agents/assistant/triggers.yaml"
    path = _report_398(
        tmp_path,
        casabak=[rel],
        entries_dropped=[{"path": rel, "names": ["bad"], "reason": "r"}],
        merged=[{"path": rel, "displaced_local": ["mine"], "conflicted": [],
                 "reinserted": [], "kept_local": [], "tracked_image": [],
                 "deleted": [], "pre_sync_sha": "SHA1"}])
    await casa_core.notify_config_sync(_Manager(ep), report_path=path)
    assert ep.messages
    assert ep.messages[0].count(rel) == 1


async def test_two_concurrent_callers_send_the_heads_up_once(
        tmp_path, monkeypatch):
    """#1688: notify_config_sync holds the operator notice lock and reads the
    report after acquiring it, so a caller queued behind a send in flight
    finds the report marked and does not send it again."""
    monkeypatch.setattr(casa_core, "_OPERATOR_NOTICE_LOCK", asyncio.Lock())
    rp = tmp_path / "config-sync-report.json"
    _report(rp, conflicts=[{"path": "agents/assistant/runtime.yaml"}])
    gate = asyncio.Event()

    class _HeldEndpoint(_Endpoint):
        async def send(self, text, context):
            self.messages.append(text.text)
            await gate.wait()
            return DeliveryOutcome.DELIVERED

    ep = _HeldEndpoint()
    first = asyncio.create_task(
        casa_core.notify_config_sync(_Manager(ep), report_path=str(rp)))
    while not ep.messages:
        await asyncio.sleep(0)
    second = asyncio.create_task(
        casa_core.notify_config_sync(_Manager(ep), report_path=str(rp)))
    for _ in range(5):
        await asyncio.sleep(0)       # let the second caller run to its await
    gate.set()
    await asyncio.gather(first, second)

    assert len(ep.messages) == 1
    assert _notified(rp)


# --- a runtime.yaml whose name lists were merged ----------------------------

_RUNTIME = "agents/assistant/runtime.yaml"
_SHIPPED = (Path(__file__).resolve().parents[1]
            / "casa" / "rootfs" / "opt" / "casa" / "defaults")


def _shipped_runtime(*, add=(), drop=(), max_turns=80, comment="") -> str:
    """The shipped assistant runtime.yaml with allowed tools added after
    ``Read`` or dropped, and its turn limit set."""
    text = (_SHIPPED / _RUNTIME).read_text(encoding="utf-8")
    for old, new in (
            [("    - Read\n",
              "    - Read\n" + "".join(f"    - {n}\n" for n in add))]
            + [(f"    - {n}\n", "") for n in drop]
            + [("  max_turns: 80\n", f"  max_turns: {max_turns}\n")]):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return comment + text


def _synced_report(tmp_path, *, baseline, default, installed) -> str:
    """The report the real start-time sync writes for the shipped agents with
    a customised assistant runtime.yaml, at a release that changed its
    default."""
    import config_sync
    import shutil
    for tree, text in (("baseline", baseline), ("defaults", default),
                       ("live", installed)):
        for part in ("agents", "policies"):
            shutil.copytree(_SHIPPED / part, tmp_path / tree / part)
        (tmp_path / tree / _RUNTIME).write_text(text, encoding="utf-8")
    report_path = tmp_path / "config-sync-report.json"
    config_sync.run(
        defaults_dir=tmp_path / "defaults", config_dir=tmp_path / "live",
        baseline_dir=tmp_path / "baseline", report_path=report_path,
        image_version="v9.9.9")
    return str(report_path)


async def test_the_notice_names_added_and_removed_entries(tmp_path):
    path = _synced_report(
        tmp_path,
        baseline=_shipped_runtime(),
        default=_shipped_runtime(
            add=["WebFetch"], drop=["mcp__casa-framework__send_media"]),
        installed=_shipped_runtime(add=["WebSearch"]))
    ep = _Endpoint()
    await casa_core.notify_config_sync(_Manager(ep), report_path=path)
    assert ep.messages == [
        "v9.9.9 changed agents/assistant/runtime.yaml: "
        "added tools.allowed: WebFetch; "
        "removed tools.allowed: mcp__casa-framework__send_media. "
        "Your own changes were kept."]
    assert _notified(path)


async def test_a_merge_that_applied_nothing_is_silent(tmp_path):
    """The release changed only a comment: the customised file is left as it
    is and nothing is said."""
    path = _synced_report(
        tmp_path,
        baseline=_shipped_runtime(),
        default=_shipped_runtime(comment="# a new explanation\n"),
        installed=_shipped_runtime(add=["WebSearch"]))
    assert len(json.loads(Path(path).read_text())["merged"]) == 1
    ep = _Endpoint()
    await casa_core.notify_config_sync(_Manager(ep), report_path=path)
    assert ep.messages == []


async def test_replaced_settings_are_named_beside_the_kept_lists(tmp_path):
    """Release and person both changed a setting outside the lists: the
    release's is taken, which the overwrite line reports, and the list line
    says the lists were kept."""
    path = _synced_report(
        tmp_path,
        baseline=_shipped_runtime(),
        default=_shipped_runtime(add=["WebFetch"], max_turns=90),
        installed=_shipped_runtime(add=["WebSearch"], max_turns=40))
    ep = _Endpoint()
    await casa_core.notify_config_sync(_Manager(ep), report_path=path)
    [message] = ep.messages
    overwrite, lists = message.split("\n")
    assert overwrite.startswith(
        "Heads up: applying v9.9.9 overwrote 1 of your config "
        "customization(s) so casa would keep booting: "
        "agents/assistant/runtime.yaml.")
    assert lists == (
        "v9.9.9 changed agents/assistant/runtime.yaml: "
        "added tools.allowed: WebFetch. "
        "Your tool and server lists were kept; other settings were replaced.")


async def test_a_reverted_list_merge_is_reported_as_an_overwrite_only(tmp_path):
    ep = _Endpoint()
    path = _report_398(tmp_path, casabak=[_RUNTIME], merged=[{
        "path": _RUNTIME, "added": ["tools.allowed: Edit"], "removed": [],
        "top_level_changed": False, "reverted": True, "pre_sync_sha": None}])
    await casa_core.notify_config_sync(_Manager(ep), report_path=path)
    [message] = ep.messages
    assert message.startswith("Heads up: applying v0.149.0 overwrote 1 ")
    assert "kept" not in message


# --- a pass run by a live reload tells the person as a start does -----------

_VOICE = "agents/assistant/voice.yaml"


def _shipped_voice(cadence="natural", tone="[direct, warm, dry]") -> str:
    text = (_SHIPPED / _VOICE).read_text(encoding="utf-8")
    for old, new in (("cadence: natural\n", f"cadence: {cadence}\n"),
                     ("tone: [direct, warm, dry]\n", f"tone: {tone}\n")):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


def _sync_trees(tmp_path, files) -> dict:
    """The shipped agents and policies as the last release's baseline, this
    release's defaults and the live config, with each ``rel: (baseline,
    default, installed)`` of *files* written over them; the paths
    ``config_sync.run`` and the reload handler use."""
    import shutil
    roots = {"baseline": tmp_path / "data" / "config-baseline",
             "defaults": tmp_path / "defaults", "live": tmp_path / "live"}
    for i, root in enumerate(roots.values()):
        for part in ("agents", "policies"):
            shutil.copytree(_SHIPPED / part, root / part)
        for rel, texts in files.items():
            (root / rel).write_text(texts[i], encoding="utf-8")
    return {"defaults_dir": roots["defaults"], "config_dir": roots["live"],
            "baseline_dir": roots["baseline"],
            "report_path": tmp_path / "data" / "config-sync-report.json"}


def _sync(paths) -> None:
    import config_sync
    config_sync.run(**paths, image_version="v9.9.9")


async def _live_reload(tmp_path, monkeypatch, endpoint) -> None:
    """The real ``reload_config_sync`` with the cascaded reloads stubbed, on
    a runtime that names no version, as the live one does."""
    import types
    import reload as reload_mod

    async def _cascade(rt, *, role=None):
        return []
    for scope in ("agents", "policies"):
        monkeypatch.setitem(reload_mod._HANDLERS, scope, _cascade)
    monkeypatch.setenv("CASA_VERSION", "v9.9.9")
    rt = types.SimpleNamespace(
        config_dir=str(tmp_path / "live"),
        defaults_dir=str(tmp_path / "defaults"),
        data_dir=str(tmp_path / "data"), channel_manager=_Manager(endpoint))
    await reload_mod.reload_config_sync(rt)


def _edited_voice(tmp_path) -> dict:
    return _sync_trees(tmp_path, {_VOICE: (
        _shipped_voice(), _shipped_voice(cadence="short"),
        _shipped_voice(tone="[direct]"))})


async def test_a_live_reload_that_overwrote_an_edited_file_tells_the_person(
        tmp_path, monkeypatch):
    paths = _edited_voice(tmp_path)
    ep = _Endpoint()
    await _live_reload(tmp_path, monkeypatch, ep)
    [message] = ep.messages
    assert message.startswith("Heads up: applying v9.9.9 overwrote 1 ")
    assert _VOICE in message
    assert _notified(paths["report_path"])


async def test_a_live_reload_that_merged_a_list_change_tells_the_person(
        tmp_path, monkeypatch):
    paths = _sync_trees(tmp_path, {_RUNTIME: (
        _shipped_runtime(), _shipped_runtime(add=["WebFetch"]),
        _shipped_runtime(add=["WebSearch"]))})
    ep = _Endpoint()
    await _live_reload(tmp_path, monkeypatch, ep)
    assert ep.messages == [
        "v9.9.9 changed agents/assistant/runtime.yaml: "
        "added tools.allowed: WebFetch. Your own changes were kept."]
    assert _notified(paths["report_path"])


async def test_a_pass_with_nothing_to_tell_keeps_a_notice_still_owed(tmp_path):
    paths = _edited_voice(tmp_path)
    _sync(paths)
    down = _Endpoint(ready=False)
    await casa_core.notify_config_sync(
        _Manager(down), report_path=str(paths["report_path"]))
    _sync(paths)                     # the next pass finds nothing to do
    report = json.loads(paths["report_path"].read_text())
    assert [c["path"] for c in report["conflicts"]] == [_VOICE]
    assert not report["notified"]
    ep = _Endpoint()
    await casa_core.notify_config_sync(
        _Manager(ep), report_path=str(paths["report_path"]))
    assert len(ep.messages) == 1 and _VOICE in ep.messages[0]


async def test_a_pass_with_something_to_tell_replaces_a_notice_still_owed(
        tmp_path):
    paths = _edited_voice(tmp_path)
    _sync(paths)
    (paths["defaults_dir"] / _RUNTIME).write_text(
        _shipped_runtime(add=["WebFetch"]), encoding="utf-8")
    (paths["config_dir"] / _RUNTIME).write_text(
        _shipped_runtime(add=["WebSearch"]), encoding="utf-8")
    _sync(paths)
    ep = _Endpoint()
    await casa_core.notify_config_sync(
        _Manager(ep), report_path=str(paths["report_path"]))
    assert ep.messages == [
        "v9.9.9 changed agents/assistant/runtime.yaml: "
        "added tools.allowed: WebFetch. Your own changes were kept."]


async def test_a_live_reload_before_telegram_is_ready_leaves_the_notice_owed(
        tmp_path, monkeypatch):
    paths = _edited_voice(tmp_path)
    down = _Endpoint(ready=False)
    await _live_reload(tmp_path, monkeypatch, down)
    assert down.messages == []
    assert not _notified(paths["report_path"])
    ep = _Endpoint()
    await casa_core.notify_config_sync(
        _Manager(ep), report_path=str(paths["report_path"]))
    assert len(ep.messages) == 1 and _VOICE in ep.messages[0]
