"""A plugin_env reload that lands a missing secret says which agent still has
to be reloaded to get the plugin.

``plugin_add`` publishes an agent's plugin binding while a required secret is
still unset, so the binding withholds the plugin, and it stays that way until
the agent's own reload. The reload that lands the secret changes no agent. Its
result names each one that is left, with the call that finishes the job, and
the waiting setup says the same instead of that it waits for secrets.

Real here: the Agent and its binding, the registry and the artifacts, the
reload handlers behind ``reload.dispatch``, the setup-episode store and its
worker. Replaced: the configuration loader, the Agent constructor (it returns
another real Agent), the routing reconciles and the report write.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import plugin_dispatch
import plugin_registry
import plugin_setup_episodes as pse
import reload as reload_mod
import tools as tools_mod
from broker_helpers import wait_until
from plugin_fixtures import entry, mk_artifact, mk_registry
from plugin_grants import setup_secrets_ready
from test_agent_plugin_binding import _make_agent

pytestmark = [pytest.mark.unit]

ID_VAR = "CASA_TEST_DRIVE_CLIENT_ID"
KEY_VAR = "CASA_TEST_DRIVE_CLIENT_KEY"
BOTH = {ID_VAR: "id", KEY_VAR: "key"}
SECRETS = "waiting for plugin secrets"
REMEDY = ("assistant must be reloaded to load this plugin before its setup "
          "can run")
UNAVAILABLE = "assistant is not available to run this plugin's setup"
CALL = "casa_reload scope=agent role="


class Rig:
    """``assistant`` is assigned ``drive``, whose server needs two variables,
    and ``lamp``, which needs none; ``butler`` is assigned ``gone``, whose
    artifact is not there; ``finance`` is a specialist with a chat of its own
    and needs one of the variables."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.mp = tmp_path, monkeypatch
        for var in BOTH:
            # setenv first, so the teardown removes what the reload writes
            monkeypatch.setenv(var, "")
            monkeypatch.delenv(var)
        monkeypatch.setattr(reload_mod, "_PLUGIN_ENV_LAST_KEYS", set())
        monkeypatch.setattr(reload_mod, "_GLOBAL_RW", reload_mod._RWLock())
        monkeypatch.setattr(reload_mod, "_LOCKS", {})
        monkeypatch.setattr(tools_mod, "_PLUGIN_TOOLS_LOCK", asyncio.Lock())
        monkeypatch.setattr(tools_mod, "_PLUGIN_TOOLS_LOCK_OWNER", None)

        self.drive = entry("drive", ["resident:assistant"])
        lamp = entry("lamp", ["resident:assistant"])
        self.gone = entry("gone", ["resident:butler"])
        notes = entry("notes", ["specialist:finance"])
        self.store = store = tmp_path / "store"
        mk_artifact(store, "lamp", lamp["artifact_id"], mcp_servers={"lamp": {}})
        mk_artifact(store, "drive", self.drive["artifact_id"], mcp_servers={
            "drive": {"env": {"ID": f"${{{ID_VAR}}}", "KEY": f"${{{KEY_VAR}}}"}}})
        mk_artifact(store, "notes", notes["artifact_id"], mcp_servers={
            "notes": {"env": {"ID": f"${{{ID_VAR}}}"}}})
        self.registry = mk_registry(
            tmp_path, [self.drive, lamp, self.gone, notes])
        plugin_registry.reload_snapshot(
            registry_path=self.registry, store_root=store)

        for role in ("assistant", "butler"):
            (tmp_path / "agents" / role).mkdir(parents=True)
        specialist = SimpleNamespace(tier_for_role=lambda role: "specialist")
        self.agents = {
            "assistant": _make_agent(tmp_path, role="assistant"),
            "butler": _make_agent(tmp_path, role="butler"),
            "finance": _make_agent(tmp_path, role="finance",
                                   agent_registry=specialist)}
        self.runtime = SimpleNamespace(
            agents=self.agents,
            role_configs={r: self._cfg(r) for r in ("assistant", "butler")},
            specialist_registry=MagicMock(), trigger_registry=MagicMock(),
            agent_registry=MagicMock(), bus=MagicMock(), policy_lib=None,
            config_dir=str(tmp_path), agents_dir=str(tmp_path / "agents"),
            draining=[], refresh_personality_maps=lambda: None)
        monkeypatch.setattr("agent.active_runtime", self.runtime, raising=False)
        monkeypatch.setattr("policies.load_policies", lambda *a, **k: None)
        monkeypatch.setattr("agent_registry.AgentRegistry.build",
                            lambda **k: MagicMock())
        monkeypatch.setattr(
            "agent_loader.load_agent_from_dir",
            lambda agent_dir, *a, **k: self._cfg(str(agent_dir).rsplit("/", 1)[-1]))
        monkeypatch.setattr(
            reload_mod, "_construct_agent",
            lambda *, cfg, runtime, agent_registry=None:
                _make_agent(self.tmp, role=cfg.role))
        monkeypatch.setattr(reload_mod, "_start_bus_loop", lambda *a: None)
        monkeypatch.setattr(reload_mod, "_refresh_role_map", lambda *a, **k: [])

        async def _nothing(*a, **k):
            return None
        monkeypatch.setattr(reload_mod, "_register_and_reconcile_async", _nothing)
        for seam in ("trigger_reconcile.reconcile_from_runtime",
                     "callback_reconcile.reconcile_from_runtime",
                     "event_reconcile.reconcile_plugin_events"):
            monkeypatch.setattr(seam, _nothing)

        # What the setup rows of each written health report say.
        self.reports: list[list[str]] = []
        monkeypatch.setattr(
            tools_mod, "_regenerate_plugin_health",
            lambda extra: self.reports.append(
                [row["detail"] for row in pse.health_issues()]))

        self.dispatched: list[str] = []
        self.targets = ["resident:assistant"]
        monkeypatch.setattr(pse, "STORE_PATH", tmp_path / "episodes.json")
        for name in ("_worker_task", "_lock", "_kick", "_retry_task"):
            monkeypatch.setattr(pse, name, None)

    @staticmethod
    def _cfg(role):
        return SimpleNamespace(role=role, triggers=[], channels=[],
                               character=SimpleNamespace(name=role, card=""))

    async def published(self):
        """What ``plugin_add`` leaves: every binding published without the
        plugin it has no secrets for, the setup approved and waiting."""
        for agent in self.agents.values():
            await agent._get_plugin_resolution()
        assert self.bound() == {
            "assistant": {"lamp"}, "butler": set(), "finance": set()}

        async def _dispatch(role, text, context):
            self.dispatched.append(role)
            return True

        async def _notify(text):
            return None
        pse.configure(
            dispatch=_dispatch, notify_operator=_notify,
            resolve_registry_entry=lambda plugin: {
                "artifact_id": self.drive["artifact_id"],
                "targets": self.targets,
                "granted_tools": ["mcp__plugin_drive_drive"],
                "setup_tool": "setup_drive"},
            secrets_ready=lambda plugin: setup_secrets_ready(
                plugin_registry.resolve_all(), plugin),
            execution_ready=lambda role, plugin, aid:
                plugin_dispatch.execution_ready(
                    self.agents.get(role), plugin, aid))
        pse.ensure_obligation(
            plugin="drive", artifact_id=self.drive["artifact_id"],
            consent_pending=False)
        pse.open_round(plugin="drive", artifact_id=self.drive["artifact_id"],
                       identities=[])
        pse.start_worker()
        await wait_until(lambda: self.episode().get("last_error") == SECRETS)

    def bound(self):
        return {r: set(a.active_plugin_binding) for r, a in self.agents.items()}

    def episode(self):
        (row,) = pse.episodes()
        return row

    async def reload(self, **entries):
        """The conf file now holds *entries*; the reload as the tool runs it."""
        self.mp.setattr("plugin_env_conf.read_entries", lambda: entries)
        return await tools_mod._run_reload("plugin_env", runtime=self.runtime)

    async def reload_agent(self, role):
        result = await tools_mod._run_reload(
            "agent", runtime=self.runtime, role=role)
        assert result["status"] == "ok", result


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    yield r
    for task in (pse._worker_task, pse._retry_task):
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


# -- the result names the agents that are left -------------------------------


async def test_the_result_names_each_agent_to_reload(rig):
    """The resident and the specialist whose plugin resolves now, each with
    that plugin only. Not the one left without a plugin for another reason,
    also when that plugin resolves now too."""
    await rig.published()
    mk_artifact(rig.store, "gone", rig.gone["artifact_id"],
                mcp_servers={"gone": {}})
    plugin_registry.reload_snapshot(
        registry_path=rig.registry, store_root=rig.store)
    assert [p.name for p in
            plugin_registry.resolve_for("resident:butler").plugins] == ["gone"]
    before, bound = dict(rig.agents), rig.bound()

    result = await rig.reload(**BOTH)

    assert result["status"] == "ok" and "failures" not in result
    assistant, finance = result["reload_next"]
    assert "without drive, " in assistant and f"{CALL}assistant " in assistant
    # whether a setup waits is the episode's to say; `notes` has none at all
    assert "setup" not in assistant + finance
    assert "reload_unchecked" not in result
    assert "without notes, " in finance and f"{CALL}finance " in finance
    # named, not done: the same agents, still without the plugin
    assert rig.agents == before and rig.bound() == bound


async def test_a_plugin_still_missing_a_secret_names_nobody(rig):
    await rig.published()
    result = await rig.reload(**{KEY_VAR: "key"})
    assert result["status"] == "ok" and "reload_next" not in result


async def test_an_agent_is_named_until_it_is_reloaded(rig):
    await rig.published()
    await rig.reload(**BOTH)
    # nothing new in the conf file, but the step was not taken yet
    assert len((await rig.reload(**BOTH))["reload_next"]) == 2

    await rig.reload_agent("assistant")
    (left,) = (await rig.reload(**BOTH))["reload_next"]
    assert f"{CALL}finance " in left


async def test_no_agent_is_named_when_none_was_waiting(rig):
    """An agent that resolved nothing yet takes the plugin by itself."""
    result = await rig.reload(**BOTH)
    assert result["status"] == "ok" and "reload_next" not in result


async def test_an_agent_that_could_not_be_checked_is_said_so(rig, monkeypatch):
    """One failed lookup neither drops the other agents nor reads as "nothing
    to reload", and the reload stands."""
    await rig.published()
    resolve_for = plugin_registry.resolve_for

    def broken(target):
        if target == "specialist:finance":
            raise OSError("disk gone")
        return resolve_for(target)
    monkeypatch.setattr(plugin_registry, "resolve_for", broken)
    result = await rig.reload(**BOTH)
    assert result["status"] == "ok" and "failures" not in result
    assert "plugin_env_changed" in result["actions"]
    (named,) = result["reload_next"]
    assert f"{CALL}assistant " in named
    assert result["reload_unchecked"] == ["finance"]


@pytest.mark.parametrize("lookup", ["answers", "fails"])
async def test_an_agent_reloaded_during_the_check_is_not_named(
        rig, monkeypatch, lookup):
    await rig.published()
    resolve_for = plugin_registry.resolve_for
    looking, go_on = threading.Event(), threading.Event()

    def slow(target):
        if target == "resident:assistant" and not go_on.is_set():
            looking.set()
            assert go_on.wait(10)
            if lookup == "fails":
                raise OSError("disk gone")
        return resolve_for(target)
    monkeypatch.setattr(plugin_registry, "resolve_for", slow)

    reloading = asyncio.create_task(rig.reload(**BOTH))
    try:
        assert await asyncio.to_thread(looking.wait, 5)
        # the swap alone: the health refresh the tool adds after it queues
        # behind the reload that is being checked here
        swapped = await reload_mod.dispatch(
            "agent", runtime=rig.runtime, role="assistant")
        assert swapped["status"] == "ok", swapped
    finally:
        go_on.set()
    result = await reloading
    (named,) = result["reload_next"]
    assert f"{CALL}finance " in named
    assert "reload_unchecked" not in result


# -- the waiting setup names the same remedy ---------------------------------


async def test_the_waiting_setup_asks_for_the_reload_and_then_runs_once(rig):
    await rig.published()

    await rig.reload(**BOTH)
    # the report this reload wrote, before the worker looked again
    assert rig.reports[-1] == [REMEDY]
    await wait_until(lambda: rig.episode()["last_error"] == REMEDY)
    assert rig.dispatched == []

    await rig.reload_agent("assistant")
    await wait_until(lambda: rig.episode()["status"] == "dispatched")
    assert rig.dispatched == ["assistant"]


async def test_a_recorded_hold_is_reported_only_while_it_stands(rig):
    """The report reads the gates again: it neither keeps naming a hold that
    ended nor names the remedy while a secret is missing."""
    await rig.published()
    pse._worker_task.cancel()
    details = lambda: [row["detail"] for row in pse.health_issues()]  # noqa: E731
    assert details() == [SECRETS]
    await rig.reload(**BOTH)
    assert details() == [REMEDY]

    rig.agents["assistant"]._plugin_snapshot = None     # what a reload leaves
    assert details() == [""]

    await rig.agents["assistant"]._get_plugin_resolution()
    await rig.reload()
    pse._update_episode(rig.episode()["id"], last_error=REMEDY)
    assert details() == [SECRETS]


async def test_a_specialists_setup_never_asks_for_a_reload(rig):
    """A delegated specialist resolves its plugins for each delegation."""
    rig.targets = ["specialist:finance"]
    await rig.published()
    pse._worker_task.cancel()
    await rig.reload(**BOTH)
    assert rig.reports[-1] == [""]


async def test_another_hold_is_reported_as_recorded(rig):
    await rig.published()
    pse._worker_task.cancel()
    pse._update_episode(rig.episode()["id"],
                        last_error="waiting for live trigger route")
    await rig.reload(**BOTH)
    assert rig.reports[-1] == ["waiting for live trigger route"]


async def test_a_setup_whose_agent_is_gone_asks_for_no_reload(rig):
    """There is nothing a reload of it could load."""
    await rig.published()
    gone = rig.agents.pop("assistant")
    await rig.reload(**BOTH)
    assert rig.reports[-1] == [UNAVAILABLE]
    await wait_until(lambda: rig.episode()["last_error"] == UNAVAILABLE)

    # and the report does not keep saying so once the agent is there
    rig.agents["assistant"] = gone
    assert [row["detail"] for row in pse.health_issues()] == [REMEDY]


async def test_a_readiness_check_that_fails_asks_for_no_reload(rig, monkeypatch):
    await rig.published()

    def broken(role, plugin, artifact_id):
        raise RuntimeError("no answer")
    monkeypatch.setattr(pse, "_execution_ready", broken)
    await rig.reload(**BOTH)
    assert rig.reports[-1] == [UNAVAILABLE]
    await wait_until(lambda: rig.episode()["last_error"] == UNAVAILABLE)
    assert rig.dispatched == []


async def test_the_reason_an_earlier_release_stored_is_read_again(rig):
    await rig.published()
    pse._worker_task.cancel()
    await rig.reload(**BOTH)
    pse._update_episode(rig.episode()["id"],
                        last_error="waiting for target agent reload")
    details = lambda: [row["detail"] for row in pse.health_issues()]  # noqa: E731
    assert details() == [REMEDY]
    rig.agents["assistant"]._plugin_snapshot = None     # what a reload leaves
    assert details() == [""]
