"""A specialist's list of the colleagues it may ask.

A specialist's own folder under ``agents/specialists/`` is rebuilt from its
installed package and anything extra in it is deleted, so its list is kept
beside its install, in ``specialists/<slug>/delegates.yaml``. The loader reads
it there for the specialist tier; the configurator sets it with one typed tool,
``specialist_set_delegates``, that writes the file itself and reloads the
specialist.
"""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

import agent_loader
from approval_values import record_specialist_ack
from config import DelegateEntry
from specialist_install import commit_specialist_install, uninstall_specialist
from specialist_install_consent import SpecialistInstallAckStore
from specialist_materialize import (
    current_specialist_roles_dir,
    materialize_specialist_operational_files,
)
from test_agent_loader import _policies_file, _seed_role_artifact, _seed_specialist, _w
from test_specialist_install import _staged_inspection

SLUG = "mtg"
BUTLER = {"agent": "butler", "purpose": "house devices",
          "when": "a question needs the state of the house"}


@pytest.fixture(autouse=True)
def _restore_active_specialist_index():
    """A reload publishes the index it built (a process-wide global); keep it
    from leaking into other test files."""
    import specialist_registry
    original = specialist_registry._active_index
    yield
    specialist_registry._active_index = original


def _install(config_dir: Path) -> tuple[Path, Path]:
    """Install the test specialist through the real pipeline under
    *config_dir*; returns ``(specialists_dir, agents_specialists_dir)``."""
    inspection = _staged_inspection(config_dir.parent)
    acks = SpecialistInstallAckStore(path=config_dir.parent / "acks.json")
    values = record_specialist_ack(acks, inspection)
    specialists_dir = config_dir / "specialists"
    agents_specialists_dir = config_dir / "agents" / "specialists"
    commit_specialist_install(
        inspection=inspection, config={}, secret_names_provided=frozenset(), acks=acks,
        approved_values=values, specialists_dir=specialists_dir,
        agents_specialists_dir=agents_specialists_dir)
    return specialists_dir, agents_specialists_dir


def _write_list(specialists_dir: Path, entries: list[dict], slug: str = SLUG) -> Path:
    path = specialists_dir / slug / "delegates.yaml"
    path.write_text(yaml.safe_dump({"schema_version": 1, "delegates": entries}),
                    encoding="utf-8")
    return path


def _load(specialists_dir: Path, agents_specialists_dir: Path, roles_dir: str | None = None):
    roles_dir = roles_dir or current_specialist_roles_dir(
        specialists_dir=specialists_dir, agents_specialists_dir=agents_specialists_dir)
    return agent_loader.load_agent_from_dir(
        str(agents_specialists_dir / SLUG), policies=None, roles_dir=roles_dir,
        specialists_root=specialists_dir)


def test_a_specialists_list_is_read_from_its_instance_folder(tmp_path: Path) -> None:
    specialists_dir, asd = _install(tmp_path / "config")
    path = _write_list(specialists_dir, [BUTLER])

    cfg = _load(specialists_dir, asd)

    assert path == agent_loader.specialist_delegates_path(
        SLUG, specialists_root=specialists_dir)
    assert cfg.delegates == [DelegateEntry(**BUTLER)]
    assert not (asd / SLUG / "delegates.yaml").exists()


def test_the_list_survives_a_rebuild_of_the_specialists_folder(tmp_path: Path) -> None:
    specialists_dir, asd = _install(tmp_path / "config")
    _write_list(specialists_dir, [BUTLER])
    roles_dir = current_specialist_roles_dir(
        specialists_dir=specialists_dir, agents_specialists_dir=asd)
    before = _load(specialists_dir, asd, roles_dir)
    old_target = os.readlink(asd / SLUG)

    # A changed persona renders different files: the folder is rebuilt.
    materialize_specialist_operational_files(
        agents_specialists_dir=asd, slug=SLUG, role=before.role_slot,
        persona=dataclasses.replace(before.persona_pack, archetype="advisor"),
        binding_digest=before.binding_digest, component_root=before.active_tuple_root)

    assert os.readlink(asd / SLUG) != old_target
    assert not (asd / old_target).exists()
    after = _load(specialists_dir, asd, roles_dir)
    assert after.delegates == [DelegateEntry(**BUTLER)]


def test_a_bad_list_fails_that_specialist_only(tmp_path: Path) -> None:
    asd = tmp_path / "agents" / "specialists"
    roles_dir = tmp_path / "roles"
    root = tmp_path / "specialists"
    for slug in ("alpha", "beta"):
        _seed_specialist(asd, slug)
        _seed_role_artifact(roles_dir, "specialist", slug)
        (root / slug).mkdir(parents=True)
    _write_list(root, [BUTLER], slug="alpha")
    _write_list(root, [{"agent": "butler", "purpose": "house devices"}], slug="beta")

    found, failed = agent_loader.load_all_specialists(
        str(asd), roles_dir=str(roles_dir), specialists_root=root)

    assert found["alpha"].delegates == [DelegateEntry(**BUTLER)]
    assert [name for name, _ in failed] == ["beta"]
    assert "delegates.yaml" in failed[0][1]


def test_uninstall_removes_the_list(tmp_path: Path) -> None:
    specialists_dir, asd = _install(tmp_path / "config")
    path = _write_list(specialists_dir, [BUTLER])

    uninstall_specialist(slug=SLUG, specialists_dir=specialists_dir,
                         agents_specialists_dir=asd)

    assert not path.exists()


async def test_the_configurator_cannot_write_the_list_by_hand() -> None:
    """The tool writes the file from inside Casa; the configurator's own
    Write/Edit of that path stays denied by the managed-tree guard."""
    from hooks import make_managed_component_guard
    out = await make_managed_component_guard()(
        {"tool_name": "Write",
         "tool_input": {"file_path": f"/config/specialists/{SLUG}/delegates.yaml"}},
        None, {})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    # the refusal names the tool that sets the list
    assert "specialist_set_delegates" in out["hookSpecificOutput"]["permissionDecisionReason"]


# --- the tool ---------------------------------------------------------------


class _Registry:
    """The specialist registry's scan, over this test's tree (production
    reads the same tree through its default root)."""

    def __init__(self, asd: Path, root: Path) -> None:
        self._asd, self._root, self._configs = asd, root, {}

    def load(self, *, roles_dir=None) -> None:
        found, failed = agent_loader.load_all_specialists(
            str(self._asd), roles_dir=roles_dir, specialists_root=self._root)
        assert failed == []
        self._configs = found

    def all_configs(self) -> dict:
        return dict(self._configs)


def _payload(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])


async def _call(role: str, args: dict) -> dict:
    import agent as agent_mod
    import tools
    token = agent_mod.origin_var.set({"role": role})
    try:
        return _payload(await tools.specialist_set_delegates.handler(args))
    finally:
        agent_mod.origin_var.reset(token)


async def test_set_delegates_writes_validates_and_reloads(tmp_path, monkeypatch) -> None:
    import agent as agent_mod
    import reload as reload_mod
    import tools
    from runtime import CasaRuntime

    config_dir = tmp_path / "config"
    specialists_dir, asd = _install(config_dir)
    _policies_file(config_dir / "policies")
    registry = _Registry(asd, specialists_dir)
    registry.load(roles_dir=current_specialist_roles_dir(
        specialists_dir=specialists_dir, agents_specialists_dir=asd))
    runtime = CasaRuntime(
        agents={}, role_configs={}, specialist_registry=registry,
        agent_registry=MagicMock(), trigger_registry=MagicMock(),
        mcp_registry=MagicMock(), session_registry=MagicMock(),
        channel_manager=MagicMock(), bus=MagicMock(), policy_lib=MagicMock(),
        config_dir=str(config_dir), agents_dir=str(config_dir / "agents"),
        home_root=str(tmp_path / "home"), defaults_root=str(tmp_path / "defaults"))
    monkeypatch.setattr(agent_mod, "active_runtime", runtime, raising=False)
    monkeypatch.setattr(reload_mod, "_construct_agent",
                        lambda *, cfg, runtime, agent_registry=None:
                        SimpleNamespace(config=cfg, handle_message=None))
    monkeypatch.setattr(tools, "_agent_registry", tools._agent_registry)
    monkeypatch.setattr(tools, "_agent_role_map", {
        "butler": SimpleNamespace(kind="resident"),
        SLUG: registry.all_configs()[SLUG]})
    path = agent_loader.specialist_delegates_path(SLUG, specialists_root=specialists_dir)

    # Any other caller is refused exactly as the other configurator-only tools refuse.
    for role in ("assistant", SLUG):
        assert await _call(role, {"slug": SLUG, "delegates": [BUTLER]}) == _payload(
            tools._refuse_unprivileged("specialist_set_delegates", role))
    # The specialist itself, or a role Casa does not know, is not a colleague.
    for name in (SLUG, "ghost"):
        out = await _call("configurator", {"slug": SLUG,
                                           "delegates": [{**BUTLER, "agent": name}]})
        assert (out["status"], out["kind"]) == ("error", "unknown_agent")
    assert not path.exists()

    out = await _call("configurator", {"slug": SLUG, "delegates": [BUTLER]})

    assert (out["status"], out["reload"]["status"]) == ("ok", "ok"), out
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "schema_version": 1, "delegates": [BUTLER]}
    assert [p.name for p in path.parent.glob(".*.tmp")] == []
    assert runtime.agents[SLUG].config.delegates == [DelegateEntry(**BUTLER)]
    assert tools._agent_role_map[SLUG].delegates == [DelegateEntry(**BUTLER)]

    out = await _call("configurator", {"slug": SLUG, "delegates": []})

    assert (out["status"], out["reload"]["status"]) == ("ok", "ok"), out
    assert not path.exists()
    assert runtime.agents[SLUG].config.delegates == []


def _tree(root: Path) -> dict:
    """Every entry under *root* with its bytes (files) or kind."""
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() and not p.is_symlink()
                                       else os.readlink(p) if p.is_symlink() else "dir")
            for p in sorted(root.rglob("*"))}


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """The test specialist installed under a config root the tool sees, with
    a role map holding it, a resident and the configurator."""
    import agent as agent_mod
    import tools
    config_dir = tmp_path / "config"
    specialists_dir, asd = _install(config_dir)
    roles_dir = current_specialist_roles_dir(
        specialists_dir=specialists_dir, agents_specialists_dir=asd)
    monkeypatch.setattr(agent_mod, "active_runtime",
                        SimpleNamespace(config_dir=str(config_dir)), raising=False)
    monkeypatch.setattr(tools, "_agent_role_map", {
        "assistant": SimpleNamespace(kind="resident"),
        "configurator": SimpleNamespace(kind="executor"),
        SLUG: _load(specialists_dir, asd, roles_dir)})
    return tmp_path


@pytest.mark.parametrize("slug", [
    "ghost", "assistant", "configurator", "../assistant", "a/b",
    "/config/specialists/mtg", "", 7, None])
async def test_the_tool_refuses_what_is_not_an_installed_specialist(installed, slug) -> None:
    if slug == "/config/specialists/mtg":
        slug = str(installed / "config" / "specialists" / SLUG)
    before = _tree(installed)

    out = await _call("configurator", {"slug": slug, "delegates": [BUTLER]})

    assert (out["status"], out["kind"]) == ("error", "not_a_specialist")
    assert _tree(installed) == before


async def test_the_tool_says_a_disabled_specialist_must_be_enabled_first(
        installed, monkeypatch) -> None:
    import agent as agent_mod
    import tools
    monkeypatch.setattr(agent_mod, "active_runtime", SimpleNamespace(
        config_dir=str(installed / "config"),
        specialist_registry=SimpleNamespace(is_disabled=lambda role: role == SLUG)))
    monkeypatch.setattr(tools, "_agent_role_map", {
        r: c for r, c in tools._agent_role_map.items() if r != SLUG})
    before = _tree(installed)

    out = await _call("configurator", {"slug": SLUG, "delegates": [BUTLER]})

    assert (out["status"], out["kind"]) == ("error", "not_a_specialist")
    assert out["message"] == (f"{SLUG!r} is installed but disabled: it has to be enabled "
                              "before its list can be changed.")
    assert _tree(installed) == before


@pytest.mark.parametrize("entries", [
    [{"agent": "assistant", "purpose": "p"}],
    ["assistant"],
])
async def test_the_tool_refuses_a_list_the_schema_refuses(installed, entries) -> None:
    before = _tree(installed)

    out = await _call("configurator", {"slug": SLUG, "delegates": entries})

    assert (out["status"], out["kind"]) == ("error", "invalid_list")
    assert _tree(installed) == before
