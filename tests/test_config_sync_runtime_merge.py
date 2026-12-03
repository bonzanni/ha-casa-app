"""A resident's ``runtime.yaml`` at a release that changes its default.

The three lists of names in it (``tools.allowed``, ``tools.disallowed``,
``mcp_server_names``) are merged name by name: a name the person added or
removed stays as they left it, a name the release adds arrives, a name the
release removes leaves. The rest of the file is one unit: it stays as
installed unless the release changed it.

Every test runs the real ``config_sync.reconcile`` over three temp trees
(the shipped defaults, the baseline of the previous release, the installed
files) with the real schema validators.
"""
from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path

import yaml

import config_sync

REL = "agents/assistant/runtime.yaml"
_SHIPPED = (Path(__file__).resolve().parents[1]
            / "casa" / "rootfs" / "opt" / "casa" / "defaults")


def _runtime(allowed, disallowed=("Bash",), servers=("casa-framework",), *,
             max_turns=20, comment="", extra="") -> str:
    """A schema-valid resident runtime.yaml with the given lists."""
    def _items(names, indent):
        return "".join(f"{indent}- {n}\n" for n in names)
    return (
        f"{comment}schema_version: 1\nkind: resident\n"
        "model:\n  source: fixed\n  value: sonnet\n"
        "tools:\n"
        f"  allowed:\n{_items(allowed, '    ')}"
        f"  disallowed:\n{_items(disallowed, '    ')}"
        f"  max_turns: {max_turns}\n"
        f"mcp_server_names:\n{_items(servers, '  ')}"
        f"{extra}"
    )


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class _Git:
    """A config repository that commits: records each snapshot message."""
    available = True

    def __init__(self) -> None:
        self.snapshots: list[str] = []

    def snapshot(self, message):
        self.snapshots.append(message)
        return f"SHA{len(self.snapshots)}"


def _trees(tmp_path, *, baseline, default, installed, rel=REL):
    _write(tmp_path / "baseline", rel, baseline)
    _write(tmp_path / "defaults", rel, default)
    _write(tmp_path / "live", rel, installed)


def _reconcile(tmp_path, *, git=None, validate_repo=None):
    live = tmp_path / "live"
    return config_sync.reconcile(
        defaults_dir=tmp_path / "defaults", config_dir=live,
        baseline_dir=tmp_path / "baseline", image_version="v9.9.9",
        git=git or _Git(),
        validate=config_sync._make_validator(live),
        validate_text=config_sync._make_text_validator(live),
        validate_repo=validate_repo,
    )


def _installed(tmp_path, rel=REL) -> dict:
    return yaml.safe_load((tmp_path / "live" / rel).read_text())


def _lists(tmp_path) -> tuple[list, list, list]:
    doc = _installed(tmp_path)
    return (doc["tools"]["allowed"], doc["tools"]["disallowed"],
            doc["mcp_server_names"])


# --- the lists --------------------------------------------------------------

def test_issue_1737_release_adds_a_tool_and_local_grant_and_deny_survive(tmp_path):
    base = _runtime(["Read", "mcp__casa-framework__ask_user"])
    default = _runtime(["Read", "mcp__casa-framework__ask_user",
                        "mcp__casa-framework__read_call"])
    installed = _runtime(
        ["Read", "mcp__casa-framework__ask_user", "mcp__homeassistant"],
        ["Bash", "Write"], ["casa-framework", "homeassistant"])
    _trees(tmp_path, baseline=base, default=default, installed=installed)
    git = _Git()

    report = _reconcile(tmp_path, git=git)

    allowed, disallowed, servers = _lists(tmp_path)
    assert allowed == ["Read", "mcp__casa-framework__ask_user",
                       "mcp__casa-framework__read_call", "mcp__homeassistant"]
    assert disallowed == ["Bash", "Write"]
    assert servers == ["casa-framework", "homeassistant"]
    assert report.conflicts == []
    [record] = report.merged
    assert record["path"] == REL
    assert record["added"] == ["tools.allowed: mcp__casa-framework__read_call"]
    assert record["removed"] == []
    # The file as it was is kept beside it and in a commit taken first; the
    # baseline moves on to this release's default.
    assert (tmp_path / "live" / (REL + ".casabak")).read_text() == installed
    assert git.snapshots == [
        "casa-sync: pre-sync snapshot before default reconcile",
        "casa-sync: default reconcile v9.9.9"]
    assert (tmp_path / "baseline" / REL).read_text() == default


def test_a_removed_grant_does_not_come_back(tmp_path):
    """The person took ``Write`` out of the allowed list and a server out of
    the server list; the release changes the list elsewhere."""
    base = _runtime(["Read", "Write", "Edit"], servers=["casa-framework", "extra"])
    default = _runtime(["Read", "Write", "Edit", "WebFetch"],
                       servers=["casa-framework", "extra"])
    installed = _runtime(["Read", "Edit"], servers=["casa-framework"])
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    allowed, _, servers = _lists(tmp_path)
    assert allowed == ["Read", "Edit", "WebFetch"]
    assert servers == ["casa-framework"]
    assert report.conflicts == []


def test_a_grant_the_release_removed_leaves_a_customised_file(tmp_path):
    base = _runtime(["Read", "mcp__casa-framework__start_job"])
    default = _runtime(["Read"])
    installed = _runtime(["Read", "mcp__casa-framework__start_job", "WebSearch"])
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    assert _lists(tmp_path)[0] == ["Read", "WebSearch"]
    [record] = report.merged
    assert record["removed"] == ["tools.allowed: mcp__casa-framework__start_job"]
    assert record["added"] == []


def test_a_default_deny_the_release_dropped_leaves_and_a_local_deny_stays(tmp_path):
    base = _runtime(["Read"], ["Bash", "Agent"])
    default = _runtime(["Read"], ["Bash"])
    installed = _runtime(["Read"], ["Bash", "Agent", "Write"])
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    assert _lists(tmp_path)[1] == ["Bash", "Write"]
    assert report.merged[0]["removed"] == ["tools.disallowed: Agent"]


def test_a_grant_re_added_after_its_removal_survives_the_next_release(tmp_path):
    """Two starts: the release removes a grant; the person puts it back; the
    next release changes the list elsewhere and the grant stays."""
    removed = "mcp__casa-framework__start_job"
    v1 = _runtime(["Read", removed])
    v2 = _runtime(["Read"])
    _trees(tmp_path, baseline=v1, default=v2,
           installed=_runtime(["Read", removed, "WebSearch"]))
    _reconcile(tmp_path)
    assert _lists(tmp_path)[0] == ["Read", "WebSearch"]

    # The person puts it back, then the next release arrives.
    _write(tmp_path / "live", REL, _runtime(["Read", "WebSearch", removed]))
    _write(tmp_path / "defaults", REL, _runtime(["Read", "Edit"]))
    report = _reconcile(tmp_path)

    assert _lists(tmp_path)[0] == ["Read", "Edit", "WebSearch", removed]
    assert report.conflicts == []


async def test_a_release_grant_for_a_denied_tool_keeps_the_deny(
        tmp_path, monkeypatch):
    """The shipped assistant, as its own loader and options builder read it:
    the release grants ``WebSearch``, the person had denied it. Both lists
    name it afterwards, and the options Casa builds for the role carry the
    deny."""
    import agent_loader
    import plugin_registry
    from agent import Agent
    from channels import ChannelManager
    from mcp_registry import McpServerRegistry
    from policies import load_policies
    from session_registry import SessionRegistry

    shipped = (_SHIPPED / REL).read_text()
    assert shipped.count("    - Read\n") == 1 and shipped.count("    - Bash\n") == 1
    assert "WebSearch" not in shipped
    default = shipped.replace("    - Read\n", "    - Read\n    - WebSearch\n")
    installed = shipped.replace("    - Bash\n", "    - Bash\n    - WebSearch\n")
    for tree, text in (("baseline", shipped), ("defaults", default),
                       ("live", installed)):
        for part in ("agents", "policies"):
            shutil.copytree(_SHIPPED / part, tmp_path / tree / part)
        _write(tmp_path / tree, REL, text)
    live = tmp_path / "live"

    report = _reconcile(
        tmp_path, validate_repo=config_sync._make_repo_validator(live))

    assert report.conflicts == [] and report.post_sync_errors == []
    assert report.merged[0]["added"] == ["tools.allowed: WebSearch"]
    doc = _installed(tmp_path)
    assert "WebSearch" in doc["tools"]["allowed"]
    assert "WebSearch" in doc["tools"]["disallowed"]

    monkeypatch.setattr(
        plugin_registry, "resolve_for",
        lambda _t: plugin_registry.ResolutionResult(registry_valid=True))
    cfg = agent_loader.load_agent_from_dir(
        str(live / "agents" / "assistant"),
        policies=load_policies(str(live / "policies" / "disclosure.yaml")))
    cfg = dataclasses.replace(
        cfg, memory=dataclasses.replace(cfg.memory, token_budget=0))
    cfg.cwd = str(tmp_path / "home")
    resident = Agent(
        config=cfg,
        session_registry=SessionRegistry(str(tmp_path / "sessions.json")),
        mcp_registry=McpServerRegistry(), channel_manager=ChannelManager())
    opts = await resident._build_options(
        channel="telegram", channel_key="k", resume_sid=None)

    assert "WebSearch" in opts.allowed_tools
    assert "WebSearch" in opts.disallowed_tools
    from claude_agent_sdk._internal.transport.subprocess_cli import (
        SubprocessCLITransport)
    argv = SubprocessCLITransport(prompt="x", options=opts)._build_command()
    assert "WebSearch" in argv[argv.index("--disallowedTools") + 1].split(",")


# --- the rest of the file ---------------------------------------------------

def test_a_release_scalar_change_arrives_with_the_local_lists(tmp_path):
    base = _runtime(["Read"], max_turns=20)
    default = _runtime(["Read"], max_turns=80)
    installed = _runtime(["Read", "WebSearch"], ["Bash", "Write"], max_turns=20)
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    doc = _installed(tmp_path)
    assert doc["tools"]["max_turns"] == 80
    assert doc["tools"]["allowed"] == ["Read", "WebSearch"]
    assert doc["tools"]["disallowed"] == ["Bash", "Write"]
    [record] = report.merged
    assert record["top_level_changed"] is False
    # Nothing of the person's was replaced: the copy beside the file is kept
    # quietly, and it is not counted as an overwrite.
    assert report.casabak == [] and report.merge_backup == [REL]


def test_a_local_scalar_edit_survives_a_list_change(tmp_path):
    base = _runtime(["Read"], max_turns=20)
    default = _runtime(["Read", "Edit"], max_turns=20)
    installed = _runtime(["Read"], max_turns=40)
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    doc = _installed(tmp_path)
    assert doc["tools"]["max_turns"] == 40
    assert doc["tools"]["allowed"] == ["Read", "Edit"]
    assert report.conflicts == []


def test_both_changing_scalars_keeps_the_lists_and_backs_up(tmp_path):
    base = _runtime(["Read"], max_turns=20)
    default = _runtime(["Read"], max_turns=80)
    installed = _runtime(["Read", "WebSearch"], ["Bash", "Write"], max_turns=40)
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    doc = _installed(tmp_path)
    assert doc["tools"]["max_turns"] == 80, "the release's settings are taken"
    assert doc["tools"]["allowed"] == ["Read", "WebSearch"]
    assert doc["tools"]["disallowed"] == ["Bash", "Write"]
    [record] = report.merged
    assert record["top_level_changed"] is True
    # The person's setting was replaced: the copy is one the notice names.
    assert report.casabak == [REL]
    assert (tmp_path / "live" / (REL + ".casabak")).read_text() == installed


def test_a_comment_only_release_change_leaves_the_bytes(tmp_path):
    base = _runtime(["Read"])
    default = _runtime(["Read"], comment="# a new explanation\n")
    installed = ("# my own note\n"
                 + _runtime(["WebSearch", "Read"], ["Bash", "Write"]))
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    assert (tmp_path / "live" / REL).read_text() == installed
    assert report.conflicts == [] and report.casabak == []
    assert not (tmp_path / "live" / (REL + ".casabak")).exists()
    assert (tmp_path / "baseline" / REL).read_text() == default


def test_a_result_equal_to_the_default_is_the_shipped_file_byte_for_byte(tmp_path):
    """The person's one change was a grant the release now removes."""
    base = _runtime(["Read", "Write", "Edit"])
    default = _runtime(["Read", "Edit", "WebFetch"],
                       comment="# shipped comment\n")
    installed = _runtime(["Read", "Write", "Edit", "WebFetch"])
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    _reconcile(tmp_path)

    assert (tmp_path / "live" / REL).read_text() == default


# --- what is not merged -----------------------------------------------------

def test_a_merged_file_failing_the_schema_takes_the_shipped_file(tmp_path):
    """The installed file carries a key the schema does not know, so no merge
    of it validates: the shipped file is taken whole, as before."""
    base = _runtime(["Read"])
    default = _runtime(["Read", "Edit"])
    installed = _runtime(["Read", "WebSearch"], extra="not_a_runtime_key: 1\n")
    _trees(tmp_path, baseline=base, default=default, installed=installed)
    git = _Git()

    report = _reconcile(tmp_path, git=git)

    assert (tmp_path / "live" / REL).read_text() == default
    assert [c["path"] for c in report.conflicts] == [REL]
    assert report.merged == [] and report.schema_forced == []


def test_a_placeholder_written_as_text_takes_the_shipped_file(tmp_path):
    base = _runtime(["Read"])
    default = _runtime(["Read", "Edit"])
    installed = _runtime(["Read", "WebSearch"], extra='cwd: "${CASA_HOME}"\n')
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    assert (tmp_path / "live" / REL).read_text() == default
    assert [c["path"] for c in report.conflicts] == [REL]
    assert report.merged == []


def test_a_list_that_is_not_a_list_of_names_takes_the_shipped_file(tmp_path):
    """``allowed: Read`` is one string, not a list of names."""
    base = _runtime(["Read"])
    default = _runtime(["Read", "Edit"])
    installed = _runtime(["Read"], ["Bash", "Write"]).replace(
        "  allowed:\n    - Read\n", "  allowed: Read\n")
    assert "allowed: Read\n" in installed
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    report = _reconcile(tmp_path)

    assert (tmp_path / "live" / REL).read_text() == default
    assert [c["path"] for c in report.conflicts] == [REL]
    assert report.merged == []


def test_a_merge_that_stops_the_tree_loading_is_reverted(tmp_path):
    """The whole-tree check fails while the person's grant is in the file:
    the merge is undone, the shipped file is installed, and the file as it was
    is kept beside it and counted as an overwrite."""
    base = _runtime(["Read"])
    default = _runtime(["Read", "Edit"])
    installed = _runtime(["Read", "WebSearch"])
    _trees(tmp_path, baseline=base, default=default, installed=installed)

    def validate_repo():
        text = (tmp_path / "live" / REL).read_text()
        return ["agent 'assistant': does not load"] if "WebSearch" in text else []

    report = _reconcile(tmp_path, validate_repo=validate_repo)

    assert (tmp_path / "live" / REL).read_text() == default
    assert (tmp_path / "live" / (REL + ".casabak")).read_text() == installed
    [record] = report.merged
    assert record["path"] == REL and record["reverted"] is True
    assert report.casabak == [REL] and report.merge_backup == []
    assert report.post_sync_errors == []


def test_the_start_reverts_a_merge_the_real_loader_rejects(tmp_path):
    """Through the start entry point with its real validators, on the shipped
    agents: the person removed the ``webhook`` channel from the assistant, and
    the release adds a trigger on that channel and a tool. The merged file
    keeps the person's channels, so the trigger no longer registers; the start
    installs the shipped file, keeps the person's text beside it, and leaves a
    tree the loader accepts."""
    import json

    import agent_loader

    shipped = (_SHIPPED / REL).read_text(encoding="utf-8")
    assert shipped.count("    - Read\n") == 1
    assert shipped.count("  - webhook\n") == 1
    default = shipped.replace("    - Read\n", "    - Read\n    - WebFetch\n")
    installed = shipped.replace("  - webhook\n", "")
    triggers_rel = "agents/assistant/triggers.yaml"
    new_trigger = (
        "  - name: evening-check\n"
        "    type: cron\n"
        "    schedule: \"0 20 * * *\"\n"
        "    channel: webhook\n"
        "    prompt_file: prompts/morning-briefing.md\n")
    for tree, text in (("baseline", shipped), ("defaults", default),
                       ("live", installed)):
        for part in ("agents", "policies"):
            shutil.copytree(_SHIPPED / part, tmp_path / tree / part)
        (tmp_path / tree / REL).write_text(text, encoding="utf-8")
    triggers = tmp_path / "defaults" / triggers_rel
    triggers.write_text(triggers.read_text(encoding="utf-8") + new_trigger,
                        encoding="utf-8")
    # The release's tree loads; so does the person's tree before the start.
    assert agent_loader.validate_config_repo(str(tmp_path / "defaults")) == []
    assert agent_loader.validate_config_repo(str(tmp_path / "live")) == []

    report_path = tmp_path / "config-sync-report.json"
    config_sync.run(
        defaults_dir=tmp_path / "defaults", config_dir=tmp_path / "live",
        baseline_dir=tmp_path / "baseline", report_path=report_path,
        image_version="v9.9.9")

    live = tmp_path / "live"
    assert (live / REL).read_text(encoding="utf-8") == default
    report = json.loads(report_path.read_text(encoding="utf-8"))
    [record] = report["merged"]
    assert record["path"] == REL and record.get("reverted") is True
    assert (live / (REL + ".casabak")).read_text(encoding="utf-8") == installed
    assert agent_loader.validate_config_repo(str(live)) == []


def test_a_specialist_runtime_is_adopted_not_merged(tmp_path):
    """An installed specialist's file has no shipped default: it is left as
    it is. And a file two levels down is never merged list by list, even with
    all three copies present."""
    adopted = "agents/specialists/finance/runtime.yaml"
    text = _runtime(["Read", "WebSearch"]).replace("resident", "specialist")
    _write(tmp_path / "live", adopted, text)
    nested = "agents/executors/helper/runtime.yaml"
    installed = _runtime(["Read", "WebSearch"])
    _trees(tmp_path, baseline=_runtime(["Read"]),
           default=_runtime(["Read", "Edit"]), installed=installed, rel=nested)

    report = _reconcile(tmp_path)

    assert (tmp_path / "live" / adopted).read_text() == text
    assert (tmp_path / "live" / nested).read_text() == _runtime(["Read", "Edit"])
    assert [c["path"] for c in report.conflicts] == [nested]
    assert report.merged == []
