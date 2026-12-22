"""#1810: a removal's data note says when the plugin's data directory stays in
use by another installed copy of the same plugin.

The Claude CLI keys a plugin's persistent data directory on the plugin's
manifest name alone, so an owned `<slug>.archive` and the resident's `archive`
share one directory. After a removal Casa reads the registry as it now stands
and names every remaining entry with the same effective manifest name
(`manifest_name`, else `name`). These drive the real tools over a real registry
file; the helper is exercised directly only where no real path can reach the
case.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_plugin_tools import _State, _pr, _wire
from test_tools_specialist_install import (  # noqa: F401 — `_approval_store` is an autouse fixture
    _approval_store, _payload, _stub_bundle_sequencer, _uninstall_txn)

pytestmark = pytest.mark.unit

FIELD = "plugin_data_still_used_by"


def _sentence(removed: str, users: str) -> str:
    return (f" The data directory of {removed} is also used by {users}, still "
            "installed: it stays in use, and revoking at the provider would end "
            "that access too.")


def _source(ch: str) -> dict:
    return {"type": "github", "repo": "o/r", "ref": "v1",
            "revision": "git:" + ch * 40, "subdir": ""}


def _artifact_id(name: str, ch: str) -> str:
    from plugin_registry import compute_artifact_id
    return compute_artifact_id(repo="o/r", revision="git:" + ch * 40, subdir="",
                               name=name)


def _unowned(name: str, ch: str = "c") -> dict:
    return {"name": name, "source": _source(ch),
            "artifact_id": _artifact_id(name, ch),
            "version": "1.0.0", "targets": ["resident:assistant"]}


def _owned(slug: str, mname: str, ch: str = "d") -> dict:
    owner = f"specialist:{slug}"
    name = f"{slug}.{mname}"
    return {"name": name, "owner": owner, "manifest_name": mname,
            "source": _source(ch), "artifact_id": _artifact_id(name, ch),
            "version": "1.0.0", "targets": [owner]}


def _write_registry(path: Path, entries: list) -> Path:
    """A real registry file. The fixture asserts its own validity: an entry the
    validator dropped would make a negative case pass for the wrong reason."""
    import plugin_registry
    path.write_text(json.dumps({"schema_version": 1, "seeded_defaults": [],
                                "plugins": entries}), encoding="utf-8")
    data = plugin_registry.load_registry(path)
    assert data.valid and len(data.entries) == len(entries), data.entry_issues
    return path


def _wire_file_registry(monkeypatch, tmp_path, entries):
    """`_wire` from test_plugin_tools, with its in-memory registry replaced by
    a real file the real load/save functions read and write."""
    import plugin_registry as preg
    real_load, real_save = preg.load_registry, preg.save_registry
    reg = _write_registry(tmp_path / "registry.json", entries)
    tools_mod = _wire(monkeypatch, tmp_path, _State(), publish=_pr())
    monkeypatch.setattr(preg, "load_registry", lambda path=None: real_load(reg))
    monkeypatch.setattr(preg, "save_registry",
                        lambda data, path=None: real_save(data, reg))

    async def ok_seq(name, targets, *, expect):
        return {"ok": True, "activation_committed": True, "runtime_ready": True,
                "reloaded": [], "reload_errors": [], "pending_targets": [],
                "verify": {}}

    monkeypatch.setattr(tools_mod, "_reload_and_verify_targets", ok_seq)
    return tools_mod, reg


async def _remove(tools_mod, name):
    r = await tools_mod.plugin_remove.handler({"name": name})
    return json.loads(r["content"][0]["text"])


# --- plugin_remove ----------------------------------------------------------


async def test_plugin_remove_names_the_owned_copy_that_still_uses_the_directory(
        monkeypatch, tmp_path):
    tools_mod, reg = _wire_file_registry(
        monkeypatch, tmp_path, [_unowned("archive"), _owned("fxkeeper", "archive")])

    out = await _remove(tools_mod, "archive")

    assert out["ok"] is True
    # The removal committed to the real file and the owned copy stayed.
    assert [e["name"] for e in json.loads(reg.read_text())["plugins"]] == [
        "fxkeeper.archive"]
    assert out[FIELD] == {"archive": ["fxkeeper.archive"]}
    assert out["plugin_data_note"] == (
        tools_mod._PLUGIN_DATA_NOTE_COMMITTED + _sentence("archive", "fxkeeper.archive"))
    assert sum((out["plugin_data_may_remain"] is True,
                out["provider_revocation_performed"] is False)) == 2
    assert "plugin_data_plugins" not in out


@pytest.mark.parametrize("other, shared", [("archive", True), ("alias", False)])
async def test_plugin_remove_goes_by_the_removed_entrys_manifest_name(
        monkeypatch, tmp_path, other, shared):
    """An unowned entry registered under another name than its manifest's: its
    data directory is its manifest name's."""
    alias = {**_unowned("alias"), "manifest_name": "archive"}
    tools_mod, _ = _wire_file_registry(
        monkeypatch, tmp_path, [alias, _owned("fx", other)])

    out = await _remove(tools_mod, "alias")

    assert out["ok"] is True
    assert out.get(FIELD) == ({"alias": ["fx.archive"]} if shared else None)


async def test_plugin_remove_of_an_unshared_plugin_keeps_the_note_as_it_was(
        monkeypatch, tmp_path):
    tools_mod, _ = _wire_file_registry(
        monkeypatch, tmp_path, [_unowned("archive"), _unowned("notes", "e")])

    out = await _remove(tools_mod, "archive")

    assert out["ok"] is True
    assert FIELD not in out
    assert out["plugin_data_note"] == tools_mod._PLUGIN_DATA_NOTE_COMMITTED


async def test_plugin_remove_does_not_count_a_different_manifest_name(
        monkeypatch, tmp_path):
    """`archive-tools` is a different plugin to the CLI, whatever its prefix."""
    tools_mod, _ = _wire_file_registry(
        monkeypatch, tmp_path,
        [_unowned("archive"), _unowned("archive-tools", "e"),
         _owned("fxkeeper", "archive-tools")])

    out = await _remove(tools_mod, "archive")

    assert out["ok"] is True
    assert FIELD not in out
    assert out["plugin_data_note"] == tools_mod._PLUGIN_DATA_NOTE_COMMITTED


# --- specialist_uninstall (the swap disclosure) -----------------------------


def _uninstall_with_registry(monkeypatch, tmp_path, dropped, remaining):
    """The uninstall double from test_tools_specialist_install, pointed at a
    real registry file holding what the swap left behind."""
    txn = _uninstall_txn(monkeypatch, dropped)
    txn.registry_path = _write_registry(tmp_path / "registry.json", remaining)
    _stub_bundle_sequencer(monkeypatch)
    return txn


async def _uninstall():
    from tools import specialist_uninstall
    return _payload(await specialist_uninstall.handler({"slug": "mtg"}))


@pytest.mark.asyncio
async def test_uninstall_names_the_resident_copy_that_still_uses_the_directory(
        monkeypatch, tmp_path):
    import tools as tools_mod
    _uninstall_with_registry(monkeypatch, tmp_path, ["mtg.archive"],
                             [_unowned("archive")])

    out = await _uninstall()

    assert out["ok"] is True
    assert out[FIELD] == {"mtg.archive": ["archive"]}
    assert out["plugin_data_plugins"] == ["mtg.archive"]
    assert out["plugin_data_note"] == (
        tools_mod._PLUGIN_DATA_NOTE_COMMITTED + _sentence("mtg.archive", "archive"))
    assert sum((out["plugin_data_may_remain"] is True,
                out["provider_revocation_performed"] is False)) == 2


@pytest.mark.asyncio
async def test_uninstall_with_no_sharer_keeps_the_note_as_it_was(
        monkeypatch, tmp_path):
    import tools as tools_mod
    _uninstall_with_registry(monkeypatch, tmp_path, ["mtg.archive"],
                             [_unowned("notes")])

    out = await _uninstall()

    assert out["ok"] is True
    assert FIELD not in out
    assert out["plugin_data_note"] == tools_mod._PLUGIN_DATA_NOTE_COMMITTED


@pytest.mark.asyncio
async def test_uninstall_of_two_plugins_names_only_the_shared_one(
        monkeypatch, tmp_path):
    _uninstall_with_registry(monkeypatch, tmp_path, ["mtg.archive", "mtg.gmail"],
                             [_unowned("archive")])

    out = await _uninstall()

    assert out[FIELD] == {"mtg.archive": ["archive"]}
    assert out["plugin_data_plugins"] == ["mtg.archive", "mtg.gmail"]
    added = out["plugin_data_note"].split("revoke at the provider if that "
                                          "access should end.", 1)[1]
    assert "mtg.archive" in added and "gmail" not in added


@pytest.mark.asyncio
async def test_another_specialists_copy_counts(monkeypatch, tmp_path):
    _uninstall_with_registry(monkeypatch, tmp_path, ["mtg.archive"],
                             [_owned("fido", "archive"), _owned("alex", "archive", "e")])

    out = await _uninstall()

    assert out[FIELD] == {"mtg.archive": ["alex.archive", "fido.archive"]}


@pytest.mark.asyncio
async def test_a_different_manifest_name_does_not_count_at_the_uninstall(
        monkeypatch, tmp_path):
    """`mtg.archive` vs an entry named `archive-tools`, and owned `mtg.y` vs an
    unowned `y2`: neither shares a directory."""
    _uninstall_with_registry(monkeypatch, tmp_path, ["mtg.archive", "mtg.y"],
                             [_unowned("archive-tools"), _unowned("y2", "e")])

    out = await _uninstall()

    assert out["ok"] is True
    assert FIELD not in out


def test_an_unreadable_registry_at_the_swap_disclosure_changes_nothing(tmp_path):
    import tools as tools_mod
    bad = tmp_path / "registry.json"
    bad.write_text("{not json", encoding="utf-8")
    txn = SimpleNamespace(owned_swap_committed=True,
                          removed_owned_names=("mtg.archive",), registry_path=bad)

    out = tools_mod._swap_removal_disclosure(txn)

    assert FIELD not in out
    assert out["plugin_data_note"] == tools_mod._PLUGIN_DATA_NOTE_COMMITTED
    assert out["plugin_data_plugins"] == ["mtg.archive"]


def test_a_raising_registry_read_at_the_swap_disclosure_changes_nothing(
        monkeypatch, tmp_path):
    import plugin_registry
    import tools as tools_mod

    def boom(path=None):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(plugin_registry, "load_registry", boom)
    txn = SimpleNamespace(owned_swap_committed=True,
                          removed_owned_names=("mtg.archive",),
                          registry_path=tmp_path / "registry.json")

    out = tools_mod._swap_removal_disclosure(txn)

    assert FIELD not in out
    assert out["plugin_data_note"] == tools_mod._PLUGIN_DATA_NOTE_COMMITTED


# --- the failed-compensation and library-kept arms --------------------------


@pytest.mark.asyncio
async def test_failed_compensation_names_the_copy_that_still_uses_the_directory(
        monkeypatch, tmp_path):
    import tools as tools_mod

    async def _comp(txn):
        return {"disk_ok": False, "runtime_ok": False}

    monkeypatch.setattr(tools_mod, "_bundle_compensate", _comp)
    txn = SimpleNamespace(
        slug="mtg", op="uninstall", owned_swap_committed=True,
        removed_owned_names=("mtg.archive",),
        registry_path=_write_registry(tmp_path / "registry.json",
                                      [_unowned("archive")]))

    env = await tools_mod._bundle_seq_failure(
        txn, {"ok": False, "kind": "bundle_sequence_failed"}, slug="mtg")

    assert env["compensation_failed"] is True
    assert env[FIELD] == {"mtg.archive": ["archive"]}
    assert env["plugin_data_note"].startswith(tools_mod._PLUGIN_DATA_NOTE_ATTEMPTED)


@pytest.mark.asyncio
async def test_a_library_kept_upgrade_names_the_copy_that_still_uses_the_directory(
        monkeypatch, tmp_path):
    """The kept arm returns before any transaction object reaches the tool, so
    it reads the registry at its standing path."""
    import plugin_registry
    import specialist_install
    import tools as tools_mod
    from specialist_install import SpecialistInstallError
    from test_tools_specialist_install import _approved_call, _inject_fake_receipt
    from test_specialist_install import _write_component
    from specialist_component import load_specialist_component
    from specialist_install import compute_install_root_digest, resolve_dependency_closure

    monkeypatch.setattr(plugin_registry, "REGISTRY_PATH", _write_registry(
        tmp_path / "registry.json", [_unowned("archive")]))
    staged = _write_component(tmp_path / "staged", slug="mtg")
    component = load_specialist_component(staged, staged / "manifest.json")
    deps = resolve_dependency_closure(component, staged)
    digest = compute_install_root_digest(
        component, deps, manifest_bytes=(staged / "manifest.json").read_bytes())

    def kept(**kw):
        exc = SpecialistInstallError("upgrade_kept_new_version", "kept")
        exc.dropped_owned_names = ("mtg.archive",)
        raise exc

    monkeypatch.setattr(specialist_install, "upgrade_specialist", kept)
    _inject_fake_receipt(monkeypatch)
    _stub_bundle_sequencer(monkeypatch)

    out = _payload(await _approved_call(tools_mod.specialist_upgrade, {
        "slug": "mtg", "component_id": component.component_id,
        "version": component.version, "staged_dir": str(staged),
        "receipt_id": "a" * 32, "root_digest": digest}))

    assert out["kind"] == "upgrade_kept_new_version", out
    assert out[FIELD] == {"mtg.archive": ["archive"]}


# --- the helper, where no real path reaches the case -------------------------


def test_the_helper_never_names_the_removed_plugin_as_its_own_sharer():
    """A real removal leaves the removed entry out of the list it reads; the
    helper must not depend on that to stay correct."""
    import tools as tools_mod
    plugins = [_unowned("archive"), _owned("mtg", "archive"), "junk", {"x": 1},
               {"name": 7}, {"name": "odd", "manifest_name": ["archive"]}]
    assert tools_mod._plugin_data_still_used_by(
        {"archive": "archive"}, plugins) == {"archive": ["mtg.archive"]}
    assert tools_mod._plugin_data_still_used_by(
        {"mtg.archive": "archive"}, plugins) == {"mtg.archive": ["archive"]}
    assert tools_mod._plugin_data_still_used_by({"a": "a"}, None) == {}


def test_the_sentence_reads_for_one_or_several_names():
    import tools as tools_mod
    base = "N."

    def note(d):
        return tools_mod._plugin_data_disclosure(base, None, d)["plugin_data_note"]

    def sentence(removed, users):
        return (f" The data directory of {removed} is also used by {users}, still "
                "installed: it stays in use, and revoking at the provider would end "
                "that access too.")

    assert note({"archive": ["fxkeeper.archive"]}) == (
        "N." + sentence("archive", "fxkeeper.archive"))
    assert note({"a.archive": ["archive", "b.archive", "c.archive"]}) == (
        "N." + sentence("a.archive", "archive, b.archive and c.archive"))
    # one sentence per removed plugin, in the order given
    assert note({"a.x": ["x"], "a.y": ["b.y", "y"]}) == (
        "N." + sentence("a.x", "x") + sentence("a.y", "b.y and y"))
    # Empty means no sentence and no field.
    assert tools_mod._plugin_data_disclosure(base, None, {}) == \
        tools_mod._plugin_data_disclosure(base)


# --- #1813: no erasure is offered while the data is shared -------------------


def _erasing(monkeypatch, tmp_path, entries):
    """Resolve every one of *entries* to an artifact that declares both
    erasers, and record every erase question Casa would post."""
    import plugin_erase_consent as pec
    import plugin_registry as preg
    art = tmp_path / "art"
    (art / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (art / ".mcp.json").write_text(json.dumps({"mcpServers": {"srv": {"command": "x"}}}))

    def resolved(e):
        return preg.ResolvedPlugin(
            name=e["name"], artifact_id=e["artifact_id"], path=str(art), version="1",
            manifest={"name": e.get("manifest_name") or e["name"], "casa": {
                "eraseTool": "erase_all", "eraseDataOnlyTool": "erase_data",
                "resultContract": {"version": 1, "tools": {
                    "erase_all": {"result": "safe"}, "erase_data": {"result": "safe"}}}}})

    monkeypatch.setattr(preg, "resolve_all", lambda: preg.ResolutionResult(
        registry_valid=True, plugins=[resolved(e) for e in entries]))
    asked: list = []
    monkeypatch.setattr(pec, "prompt_erase_choice",
                        lambda **kw: asked.append(kw) or SimpleNamespace(
                            created=True, refused=None))
    return asked


@pytest.mark.parametrize("going, staying", [
    (_owned("fxkeeper", "archive"), _unowned("archive")),
    (_unowned("archive"), _owned("fxkeeper", "archive")),
    (_owned("fxkeeper", "archive"), _owned("alex", "archive", "e")),
])
def test_an_entry_whose_data_an_installed_entry_still_uses_has_no_eraser_to_offer(
        monkeypatch, tmp_path, going, staying):
    """Either copy may be the one that goes, and the other may be owned too.
    The same entry beside one of another manifest name is offered both erasers."""
    import tools as tools_mod
    other = _unowned("notes", "f")
    for kept, offered in ((staying, []), (other, [going["name"]])):
        tools_mod, _reg = _wire_file_registry(monkeypatch, tmp_path, [going, kept])
        _erasing(monkeypatch, tmp_path, [going, kept])

        specs = tools_mod._erase_specs_for([going])

        assert [s.name for s in specs] == offered
        assert [(s.tool, s.data_tool) for s in specs] == [
            ("erase_all", "erase_data")] * len(offered)


async def test_plugin_remove_of_a_shared_plugin_asks_nothing_and_keeps_the_data(
        monkeypatch, tmp_path):
    entries = [_unowned("archive"), _owned("fxkeeper", "archive")]
    tools_mod, reg = _wire_file_registry(monkeypatch, tmp_path, entries)
    asked = _erasing(monkeypatch, tmp_path, entries)

    out = await _remove(tools_mod, "archive")

    assert out["ok"] is True and asked == []
    assert [e["name"] for e in json.loads(reg.read_text())["plugins"]] == [
        "fxkeeper.archive"]
    assert out[FIELD] == {"archive": ["fxkeeper.archive"]}
    assert out["plugin_data_may_remain"] is True and "erasure" not in out


async def test_an_erase_tapped_before_the_other_copy_was_installed_erases_nothing(
        monkeypatch, tmp_path):
    """The question was open and its Erase tap recorded while `archive` shared
    with nobody; the owned copy is installed before `erase_data=true` arrives.
    Without the rule this call consumes the tap and starts the episode."""
    import asyncio
    import plugin_erase_consent as pec
    import plugin_erasure
    from telegram_channel_double import make_transport
    entries = [_unowned("archive"), _owned("fxkeeper", "archive")]
    tools_mod, reg = _wire_file_registry(monkeypatch, tmp_path, entries)
    _erasing(monkeypatch, tmp_path, entries)
    monkeypatch.setattr(tools_mod, "_PLUGIN_TOOLS_LOCK", asyncio.Lock())
    for name, fresh in (("RECORDS", plugin_erasure.ErasureRecords()),
                        ("QUESTIONS", plugin_erasure.QuestionIds()),
                        ("FENCE", plugin_erasure.EraseFence())):
        monkeypatch.setattr(plugin_erasure, name, fresh)
    monkeypatch.setattr(pec, "CHOICES", pec.ChoiceGrants())

    class _Ch:
        chat_id = "42"
        default_agent = "assistant"
        bot_id = 111
        has_bot_id = True
        on_identity = None
    monkeypatch.setattr(tools_mod, "_channel_manager", make_transport(_Ch()),
                        raising=False)
    ran: list = []

    async def episode(specs, *a, **kw):
        ran.append([s.name for s in specs])
        return []
    monkeypatch.setattr(plugin_erasure, "run_erase_episode", episode)
    question = plugin_erasure.QUESTIONS.open("plugin:archive")
    pec.CHOICES.mint(pec.EraseChoiceKey(42, 111, 42, "plugin:archive",
                                        (entries[0]["artifact_id"],), question),
                     pec.ERASE)

    r = await tools_mod.plugin_remove.handler({"name": "archive", "erase_data": True})
    out = json.loads(r["content"][0]["text"])
    for _ in range(5):
        await asyncio.sleep(0)

    assert out["ok"] is False and out["kind"] == "erase_unavailable"
    assert "shares its data" in out["detail"]
    assert ran == []
    assert len(json.loads(reg.read_text())["plugins"]) == 2


async def test_a_row_that_is_not_an_entry_changes_no_removal(monkeypatch, tmp_path):
    """A registry row whose name is not text sits beside the plugin: the
    removal goes through as it did, and the row counts as nobody's copy."""
    import plugin_registry as preg
    tools_mod, reg = _wire_file_registry(monkeypatch, tmp_path, [_unowned("archive")])
    for junk in ([], {}):
        raw = json.loads(reg.read_text())
        raw["plugins"] = [_unowned("archive"), {"name": junk}]
        reg.write_text(json.dumps(raw), encoding="utf-8")
        assert preg.load_registry().valid
        _erasing(monkeypatch, tmp_path, [_unowned("archive")])

        assert tools_mod._data_shared_with_installed([_unowned("archive")]) == set()
        r = await tools_mod.plugin_remove.handler(
            {"name": "archive", "erase_data": False})
        assert json.loads(r["content"][0]["text"])["ok"] is True


def test_an_owned_copy_the_registry_rejects_for_colliding_still_counts(
        monkeypatch, tmp_path):
    """The unowned `archive` is also assigned to the specialist, so the
    registry rejects the specialist's own copy until `archive` is removed, and
    then accepts it again: it is an entry that stays."""
    import plugin_registry as preg
    import tools as tools_mod
    unowned = {**_unowned("archive"),
               "targets": ["resident:assistant", "specialist:fxkeeper"]}
    owned = _owned("fxkeeper", "archive")
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"schema_version": 1, "seeded_defaults": [],
                               "plugins": [unowned, owned]}), encoding="utf-8")
    real_load = preg.load_registry
    data = real_load(reg)
    assert data.valid and [e["name"] for e in data.entries] == ["archive"]
    assert [i.reason_code for i in data.entry_issues] == ["manifest_name_collision"]
    monkeypatch.setattr(preg, "load_registry", lambda path=None: real_load(reg))
    _erasing(monkeypatch, tmp_path, [unowned])

    assert tools_mod._data_shared_with_installed([unowned]) == {"archive"}
    assert tools_mod._erase_specs_for([unowned]) == []


@pytest.mark.asyncio
async def test_uninstall_of_a_specialist_whose_plugin_is_shared_asks_nothing(
        monkeypatch, tmp_path):
    import plugin_registry as preg
    before = [_owned("mtg", "archive"), _unowned("archive")]
    real_load = preg.load_registry
    reg = _write_registry(tmp_path / "before.json", before)
    # the registry as the uninstall finds it; the file the swap left is read
    # by its own path
    monkeypatch.setattr(preg, "load_registry",
                        lambda path=None: real_load(path or reg))
    asked = _erasing(monkeypatch, tmp_path, before)
    _uninstall_with_registry(monkeypatch, tmp_path, ["mtg.archive"],
                             [_unowned("archive")])

    out = await _uninstall()

    assert out["ok"] is True and asked == []
    assert out[FIELD] == {"mtg.archive": ["archive"]}
    assert out["plugin_data_may_remain"] is True and "erasure" not in out


# --- the recipes --------------------------------------------------------------


def test_an_erased_plugin_is_no_longer_named_as_sharing():
    import plugin_erasure
    import tools as tools_mod
    note = tools_mod._PLUGIN_DATA_NOTE_COMMITTED
    # a bundle that dropped two shared plugins, one of them erased
    payload = {"ok": True, "slug": "fx", **tools_mod._plugin_data_disclosure(
        note, ["fx.archive", "fx.mail"],
        {"fx.archive": ["archive"], "fx.mail": ["mail"]})}
    tools_mod._apply_erasure_to_disclosure(
        payload, [("fx.archive", "erased", plugin_erasure.EVERYTHING, [])])
    assert payload["plugin_data_plugins"] == ["fx.mail"]
    assert payload[FIELD] == {"fx.mail": ["mail"]}
    assert payload["plugin_data_note"] == tools_mod._plugin_data_disclosure(
        note, ["fx.mail"], {"fx.mail": ["mail"]})["plugin_data_note"]
    assert "fx.archive" not in payload["plugin_data_note"]
    # a removal whose one plugin was erased: the erasure's note, and no field
    payload = {"ok": True, "name": "archive", **tools_mod._plugin_data_disclosure(
        note, None, {"archive": ["fx.archive"]})}
    tools_mod._apply_erasure_to_disclosure(
        payload, [("archive", "erased", plugin_erasure.EVERYTHING, [])])
    assert FIELD not in payload and "plugin_data_may_remain" not in payload
    assert payload["plugin_data_note"] == tools_mod._ERASED_EVERYTHING_NOTE


def test_the_removal_recipes_carry_the_still_used_rule():
    import tools as tools_mod
    root = (Path(tools_mod.__file__).parent / "defaults"
            / "configurator/doctrine/recipes")

    def _flat(p):
        return " ".join((root / p).read_text().lower().split())

    for name in ("plugin/remove.md", "specialist/uninstall.md"):
        text = _flat(name)
        assert f"`{FIELD}`" in text, name
        assert "when unsure" in text, name
        # for a plugin named there: no revocation is suggested
        rule = text[text.index(f"`{FIELD}`"):]
        assert "do not suggest revoking at a provider" in rule[:260], name
