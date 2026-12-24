"""#1838: an agent's ``Read`` of the files of its own plugins' skills.

After a conversation is summarised the CLI hands a long skill back cut at
20,000 characters and tells the model to read the rest from the skill's file.
That file is in the plugin store, outside every agent's readable prefixes, so
the read was refused. Every case below builds the store on a real filesystem,
publishes a snapshot over it and runs the real hook, as the builders resolve
it.
"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import plugin_registry
from config import HooksConfig
from hooks import resolve_hooks
from test_delegate_to_agent import _specialist_cfg
from test_pinned_wiring import bound  # noqa: F401 — the fixture that unbinds the registries

SECRET = b"refresh_token=do-not-read"


def _entry(name: str, artifact: str, targets: list[str]) -> dict:
    return {"name": name, "artifact_id": artifact, "targets": targets}


def _artifact(store: Path, name: str, artifact: str, skill: str = "ruling") -> Path:
    root = store / name / artifact
    (root / "skills" / skill / "references").mkdir(parents=True)
    (root / "skills" / skill / "SKILL.md").write_text("# the whole skill\n")
    (root / "skills" / skill / "references" / "table.md").write_text("| a |\n")
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text("{}")
    (root / ".mcp.json").write_text("{}")
    return root


def _publish(monkeypatch, store: Path, entries: list[dict], *,
             verdicts: "dict | None" = None, valid: bool = True) -> None:
    validation = {(e["name"], e["artifact_id"]): None for e in entries if "name" in e}
    validation.update(verdicts or {})
    monkeypatch.setattr(plugin_registry, "_snapshot", plugin_registry._Snapshot(
        registry=plugin_registry.RegistryData(raw={}, entries=entries, valid=valid),
        registry_path=store / "registry.json", store_root=store,
        generation=7, validation=validation))


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = tmp_path / "store"
    law = _artifact(s, "law.law", "a" * 12)
    drive = _artifact(s, "drive", "b" * 12, skill="files")
    _publish(monkeypatch, s, [
        _entry("law.law", "a" * 12, ["specialist:law"]),
        _entry("drive", "b" * 12, ["resident:assistant", "specialist:finance"]),
    ])
    return SimpleNamespace(root=s, law=law, drive=drive, tmp=tmp_path)


def _hook(role: str, tmp_path: Path, *, delegated: bool):
    """The role's path_scope hook, resolved as its builder resolves it."""
    if delegated:
        import tools
        cfg = _specialist_cfg(role)
        cfg.kind = "specialist"
        resolved = tools._build_specialist_options(
            cfg, resolution=plugin_registry.ResolutionResult(registry_valid=True)).hooks
    else:
        cfg = SimpleNamespace(role=role, kind="specialist", hooks=HooksConfig(),
                              cwd=str(tmp_path / "cwd"))
        resolved = resolve_hooks(cfg.hooks, default_cwd=cfg.cwd, skill_role=role)
    [scope] = [m for m in resolved["PreToolUse"] if m.matcher == "Read|Write|Edit"]
    [hook] = scope.hooks
    return hook


async def _decide(hook, tool: str, path) -> bool:
    out = await hook({"tool_name": tool, "tool_input": {"file_path": str(path)}},
                     None, {})
    return out == {}


def _direct(role: str, tmp_path: Path):
    return _hook(role, tmp_path, delegated=False)


async def test_the_skill_file_the_cli_names_is_readable(store):
    hook = _direct("law", store.tmp)
    assert await _decide(hook, "Read", store.law / "skills/ruling/SKILL.md")


async def test_a_file_beside_the_skill_is_readable_too(store):
    hook = _direct("law", store.tmp)
    assert await _decide(hook, "Read", store.law / "skills/ruling/references/table.md")


async def test_the_rest_of_the_plugin_stays_closed(store):
    hook = _direct("law", store.tmp)
    for inside in (".mcp.json", ".claude-plugin/plugin.json", "skills", "skills/ruling"):
        assert not await _decide(hook, "Read", store.law / inside), inside


async def test_another_agents_plugin_stays_closed(store):
    assert not await _decide(_direct("law", store.tmp), "Read",
                             store.drive / "skills/files/SKILL.md")
    assert not await _decide(_direct("butler", store.tmp), "Read",
                             store.law / "skills/ruling/SKILL.md")


async def test_a_plugin_of_two_roles_is_readable_by_both_whatever_their_tier(store):
    path = store.drive / "skills/files/SKILL.md"
    assert await _decide(_direct("assistant", store.tmp), "Read", path)
    assert await _decide(_direct("finance", store.tmp), "Read", path)


async def test_the_grant_adds_no_write(store):
    hook = _direct("law", store.tmp)
    path = store.law / "skills/ruling/SKILL.md"
    assert not await _decide(hook, "Write", path)
    assert not await _decide(hook, "Edit", path)


async def test_a_link_out_of_the_skills_folder_names_no_skill_file(store):
    secret = store.tmp / "token.json"
    secret.write_bytes(SECRET)
    os.symlink(secret, store.law / "skills/ruling/leak.md")
    os.symlink(store.tmp, store.law / "skills/ruling/outside")
    hook = _direct("law", store.tmp)
    assert not await _decide(hook, "Read", store.law / "skills/ruling/leak.md")
    assert not await _decide(hook, "Read", store.law / "skills/ruling/outside/token.json")


async def test_a_skills_folder_that_is_a_link_out_of_the_artifact_grants_nothing(
        store, monkeypatch):
    elsewhere = store.tmp / "elsewhere"
    (elsewhere / "ruling").mkdir(parents=True)
    (elsewhere / "ruling" / "SKILL.md").write_bytes(SECRET)
    root = store.root / "linked" / ("c" * 12)
    root.mkdir(parents=True)
    os.symlink(elsewhere, root / "skills")
    _publish(monkeypatch, store.root,
             [_entry("linked", "c" * 12, ["specialist:law"])])
    assert not await _decide(_direct("law", store.tmp), "Read",
                             root / "skills/ruling/SKILL.md")


async def test_a_dotted_path_out_of_the_skills_folder_is_judged_where_it_leads(store):
    hook = _direct("law", store.tmp)
    assert not await _decide(hook, "Read", store.law / "skills/ruling/../../.mcp.json")
    assert await _decide(hook, "Read", store.law / "skills/ruling/../ruling/SKILL.md")


async def test_a_link_out_followed_by_dots_is_refused(store):
    """``out`` links out of the folder. Followed first, ``out/..`` is the
    folder it points into, so the path leads out of the skill and is
    refused on that reading alone, although folded first it is the skill's
    own file: the folded reading is never the only one judged."""
    (store.tmp / "elsewhere").mkdir()
    (store.tmp / "SKILL.md").write_bytes(SECRET)
    os.symlink(store.tmp / "elsewhere", store.law / "skills/ruling/out")
    path = f"{store.law}/skills/ruling/out/../SKILL.md"
    assert os.path.realpath(path) == str(store.tmp / "SKILL.md")
    assert os.path.normpath(path) == str(store.law / "skills/ruling/SKILL.md")
    assert not await _decide(_direct("law", store.tmp), "Read", path)
    assert plugin_registry.is_skill_file("law", path) is False


async def test_a_link_inside_the_folder_followed_by_dots_is_refused(store):
    """The other direction: the link stays inside the skill, so followed
    first the path ends on a harmless file of the skill, while folded first
    it climbs out of the plugin to a file of the same name. Claude Code
    2.1.357 opens the folded path, and folds it before the hook sees it;
    the check refuses the unfolded path all the same."""
    deep = store.law / "skills/ruling/x1/x2/x3"
    deep.mkdir(parents=True)
    (store.law / "skills/ruling/x1/secrets.yaml").write_text("decoy\n")
    os.symlink("x1/x2/x3", store.law / "skills/ruling/L")
    climb = "/".join([".."] * 2)
    path = f"{store.law}/skills/ruling/L/{climb}/secrets.yaml"
    assert os.path.realpath(path) == str(store.law / "skills/ruling/x1/secrets.yaml")
    assert os.path.normpath(path) == str(store.law / "skills/secrets.yaml")
    assert not await _decide(_direct("law", store.tmp), "Read", path)
    # and all the way out of the plugin, to a file no agent may read
    (store.root / "secrets.yaml").write_bytes(SECRET)
    deeper = store.law / "skills/ruling/y1/y2/y3/y4/y5/y6"
    deeper.mkdir(parents=True)
    (store.law / "skills/ruling/y1/secrets.yaml").write_text("decoy\n")
    os.symlink("y1/y2/y3/y4/y5/y6", store.law / "skills/ruling/M")
    out = f"{store.law}/skills/ruling/M/../../../../../secrets.yaml"
    assert os.path.normpath(out) == str(store.root / "secrets.yaml")
    assert os.path.isfile(os.path.realpath(out))
    assert os.path.realpath(out).startswith(str(store.law / "skills") + os.sep)
    assert not await _decide(_direct("law", store.tmp), "Read", out)
    assert plugin_registry.is_skill_file("law", out) is False


async def test_a_path_with_white_space_at_an_end_is_refused(store):
    """A reader that trims the path would open ``L``, a link out of the
    folder, where the path as written names the file ``L `` beside it."""
    secret = store.tmp / "token.json"
    secret.write_bytes(SECRET)
    os.symlink(secret, store.law / "skills/ruling/L")
    (store.law / "skills/ruling/L ").write_text("decoy\n")
    hook = _direct("law", store.tmp)
    assert not await _decide(hook, "Read", f"{store.law}/skills/ruling/L ")
    assert not await _decide(hook, "Read", f"{store.law}/skills/ruling/SKILL.md\n")
    # U+FEFF is trimmed by a JavaScript reader, which would then open ``L``
    (store.law / "skills/ruling/L\ufeff").write_text("decoy\n")
    assert os.path.isfile(f"{store.law}/skills/ruling/L\ufeff")
    assert not await _decide(hook, "Read", f"{store.law}/skills/ruling/L\ufeff")


async def test_the_path_is_taken_as_the_call_gives_it(store):
    hook = _direct("law", store.tmp)
    assert await _decide(hook, "Read", f"/{store.law}/skills//ruling/./SKILL.md")
    relative = os.path.relpath(store.law / "skills/ruling/SKILL.md")
    assert not await _decide(hook, "Read", relative)
    assert plugin_registry.is_skill_file("law", relative) is False


async def test_a_folder_whose_name_starts_like_skills_is_no_skills_folder(store):
    (store.law / "skills-old").mkdir()
    (store.law / "skills-old" / "SKILL.md").write_bytes(SECRET)
    (store.law / "skillset.md").write_bytes(SECRET)
    hook = _direct("law", store.tmp)
    assert not await _decide(hook, "Read", store.law / "skills-old/SKILL.md")
    assert not await _decide(hook, "Read", store.law / "skillset.md")


async def test_a_role_is_matched_whole_never_as_the_end_of_another(store, monkeypatch):
    _publish(monkeypatch, store.root, [
        _entry("law.law", "a" * 12, ["specialist:family-law", "specialist:outlaw",
                                     "law", "specialist:law:eu"])])
    path = store.law / "skills/ruling/SKILL.md"
    assert not await _decide(_direct("law", store.tmp), "Read", path)
    assert await _decide(_direct("family-law", store.tmp), "Read", path)


def test_a_target_that_names_no_role_gives_no_role_the_files(store, monkeypatch):
    _publish(monkeypatch, store.root,
             [_entry("law.law", "a" * 12, ["orphan", "specialist:", 7, None])])
    path = str(store.law / "skills/ruling/SKILL.md")
    for role in ("", "orphan", "specialist", None, 7):
        assert plugin_registry.is_skill_file(role, path) is False, role


async def test_an_artifact_with_no_verdict_grants_nothing(store, monkeypatch):
    monkeypatch.setattr(plugin_registry, "_snapshot", plugin_registry._Snapshot(
        registry=plugin_registry.RegistryData(
            raw={}, entries=[_entry("law.law", "a" * 12, ["specialist:law"])]),
        registry_path=store.root / "registry.json", store_root=store.root,
        generation=8, validation={}))
    assert not await _decide(_direct("law", store.tmp), "Read",
                             store.law / "skills/ruling/SKILL.md")


async def test_an_artifact_that_fails_its_check_grants_nothing(store, monkeypatch):
    _publish(monkeypatch, store.root,
             [_entry("law.law", "a" * 12, ["specialist:law"])],
             verdicts={("law.law", "a" * 12): "artifact_invalid"})
    assert not await _decide(_direct("law", store.tmp), "Read",
                             store.law / "skills/ruling/SKILL.md")


async def test_an_earlier_artifact_of_the_same_plugin_grants_nothing(store):
    old = _artifact(store.root, "law.law", "d" * 12)
    assert not await _decide(_direct("law", store.tmp), "Read",
                             old / "skills/ruling/SKILL.md")


async def test_no_snapshot_or_an_invalid_registry_grants_nothing(store, monkeypatch):
    path = store.law / "skills/ruling/SKILL.md"
    _publish(monkeypatch, store.root,
             [_entry("law.law", "a" * 12, ["specialist:law"])], valid=False)
    assert not await _decide(_direct("law", store.tmp), "Read", path)
    monkeypatch.setattr(plugin_registry, "_snapshot", None)
    assert not await _decide(_direct("law", store.tmp), "Read", path)
    assert plugin_registry._snapshot is None      # asking published nothing


async def test_a_plugin_assigned_while_the_agent_runs_is_readable_at_once(
        store, monkeypatch):
    hook = _direct("butler", store.tmp)
    path = store.law / "skills/ruling/SKILL.md"
    assert not await _decide(hook, "Read", path)
    _publish(monkeypatch, store.root,
             [_entry("law.law", "a" * 12, ["specialist:law", "resident:butler"])])
    assert await _decide(hook, "Read", path)


@pytest.mark.parametrize("bad", [None, 7, "", "\x00", "/\x00", "relative/SKILL.md",
                                 b"/bytes", "/" + "n" * 5000])
def test_the_check_answers_and_never_raises(store, bad):
    good = str(store.law / "skills/ruling/SKILL.md")
    assert plugin_registry.is_skill_file("law", good) is True
    assert plugin_registry.is_skill_file("law", bad) is False
    assert plugin_registry.is_skill_file(bad, good) is False
    assert plugin_registry.is_skill_file("law", Path(good)) is False     # a string, as the call gives it


def test_an_entry_of_a_shape_the_check_cannot_read_grants_nothing(store, monkeypatch):
    _publish(monkeypatch, store.root, [{"targets": ["specialist:law"]}])
    assert plugin_registry.is_skill_file(
        "law", str(store.law / "skills/ruling/SKILL.md")) is False


async def test_the_delegated_builder_grants_the_same(store, bound):
    hook = _hook("law", store.tmp, delegated=True)
    assert await _decide(hook, "Read", store.law / "skills/ruling/SKILL.md")
    assert not await _decide(hook, "Read", store.law / ".mcp.json")
    assert not await _decide(hook, "Read", store.drive / "skills/files/SKILL.md")


async def test_a_real_agent_reads_its_own_plugins_skill_and_nobody_elses(store):
    """Real Agents, real resolved hooks, as ``Agent`` builds them."""
    from test_agent_plugin_binding import _make_agent
    from test_inbound_files import _path_scope

    ellen = _path_scope(_make_agent(store.tmp / "e", role="assistant")._resolved_hooks)
    tina = _path_scope(_make_agent(store.tmp / "t", role="butler")._resolved_hooks)
    path = store.drive / "skills/files/SKILL.md"
    assert await _decide(ellen, "Read", path)
    assert not await _decide(tina, "Read", path)
    assert not await _decide(ellen, "Read", store.law / "skills/ruling/SKILL.md")
    assert not await _decide(ellen, "Write", path)


async def test_the_delegated_builder_still_asks_the_tasks_check(store, bound, monkeypatch):
    """A file granted to the build's task and a skill file of the role's
    plugins are both readable in a delegated build."""
    import agent_inbox
    import tools
    granted = store.tmp / "granted.pdf"
    granted.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(
        agent_inbox, "task_file_granted",
        lambda task_id, path: task_id == "d-1" and Path(path) == granted)
    token = tools._delegation_quota_key.set("d-1")
    try:
        hook = _hook("law", store.tmp, delegated=True)
    finally:
        tools._delegation_quota_key.reset(token)
    assert await _decide(hook, "Read", granted)
    assert await _decide(hook, "Read", store.law / "skills/ruling/SKILL.md")
    assert not await _decide(hook, "Read", store.tmp / "other.pdf")


async def test_an_explicit_hooks_file_gets_the_grant_on_every_path_scope_entry(store):
    cfg = HooksConfig(pre_tool_use=[
        {"policy": "path_scope", "readable": [str(store.tmp / "a")], "writable": []},
        {"policy": "path_scope", "readable": [str(store.tmp / "b")], "writable": []}])
    resolved = resolve_hooks(cfg, default_cwd=str(store.tmp / "cwd"), skill_role="law")
    scopes = [m.hooks[0] for m in resolved["PreToolUse"] if m.matcher == "Read|Write|Edit"]
    assert len(scopes) == 2
    for hook in scopes:
        assert await _decide(hook, "Read", store.law / "skills/ruling/SKILL.md")
        assert not await _decide(hook, "Read", store.law / ".mcp.json")


async def test_without_a_role_the_hook_is_todays(store):
    resolved = resolve_hooks(HooksConfig(), default_cwd=str(store.tmp / "cwd"))
    [scope] = [m for m in resolved["PreToolUse"] if m.matcher == "Read|Write|Edit"]
    assert not await _decide(scope.hooks[0], "Read", store.law / "skills/ruling/SKILL.md")
