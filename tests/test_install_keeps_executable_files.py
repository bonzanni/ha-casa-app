"""#1808: a plugin a specialist brings keeps its executable files through the
install.

The install copies the approved tree into the store read-only and then checks
the copy against the approved digests. The digest of a plugin covers each
file's owner-execute bit, so a copy that cleared it could never match.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

import plugin_registry
import specialist_install
from test_specialist_rollback_owned_generation import _install, _upgrade

_SCRIPT = "scripts/run.sh"


@pytest.fixture(autouse=True)
def _fresh_registry_snapshot(tmp_path):
    plugin_registry.reload_snapshot(registry_path=tmp_path / "snap-registry.json",
                                    store_root=tmp_path / "snap-store")
    yield


def _stored_component(ctx) -> Path:
    return specialist_install.cas_store_dir(
        ctx.inspection.root_digest,
        store_root=ctx.kw["specialists_dir"] / "store")


def _modes(root: Path) -> dict[str, int]:
    return {p.relative_to(root).as_posix(): stat.S_IMODE(p.lstat().st_mode)
            for p in root.rglob("*") if p.is_file() and not p.is_symlink()}


def test_a_plugin_with_an_executable_file_installs(tmp_path, monkeypatch):
    ctx = _install(tmp_path, monkeypatch, ["mtg"], executable=_SCRIPT)

    modes = _modes(_stored_component(ctx))
    assert modes[f"plugins/mtg/{_SCRIPT}"] == 0o500
    assert modes["plugins/mtg/README.md"] == 0o400
    assert not [rel for rel, mode in modes.items() if mode & 0o222]


def test_an_upgrade_to_a_plugin_with_an_executable_file_installs(tmp_path, monkeypatch):
    ctx = _install(tmp_path, monkeypatch, ["mtg"])

    up = _upgrade(tmp_path, monkeypatch, ctx, ["mtg"], root="v2", ref="v2",
                  sha="b" * 40, version="0.2.0", executable=_SCRIPT)

    modes = _modes(_stored_component(up))
    assert modes[f"plugins/mtg/{_SCRIPT}"] == 0o500
    assert not [rel for rel, mode in modes.items() if mode & 0o222]


def test_making_a_tree_read_only_leaves_a_link_and_its_target_alone(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    outside.chmod(0o644)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "plain.txt").write_text("x", encoding="utf-8")
    os.symlink(outside, tree / "link.txt")

    specialist_install._make_read_only(tree)

    assert stat.S_IMODE(outside.stat().st_mode) == 0o644
    assert stat.S_IMODE((tree / "plain.txt").stat().st_mode) == 0o400
