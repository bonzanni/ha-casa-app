"""#1804: an agent's ``Read`` of a file a plugin published in the handoff folder.

A plugin hands a file to another plugin by publishing it and returning the
path; the agent that holds that path can now open it with ``Read`` too. Every
refusal below builds the hostile entry on a real filesystem and runs the real
hook, as ``tests/test_plugin_handoff.py`` does for ``capture``.
"""
from __future__ import annotations

import os
import time

import pytest

import casa_handoff as ch
import plugin_handoff as ph
from hooks import make_path_scope_hook_v2, resolve_hooks

CTX: dict = {"signal": None}
TEXT = b"[p.1]\nRental agreement\n"
SECRET = b"refresh_token=do-not-read"


@pytest.fixture(autouse=True)
def _clean_module_state():
    ph._reset_for_tests()
    yield
    ph._reset_for_tests()


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = str(tmp_path / "handoff")
    ph.provision(r)
    monkeypatch.setattr(ph, "_root", r)
    return r


@pytest.fixture
def secret(tmp_path):
    p = tmp_path / "token.json"
    p.write_bytes(SECRET)
    return str(p)


def _plant(root: str, producer: str = "archive") -> str:
    d = os.path.join(root, producer, ch.new_id(time.time()))
    os.makedirs(d)
    return d


def _hook():
    # A resident's default scope: nothing readable but what is granted.
    return make_path_scope_hook_v2(writable=[], readable=[])


async def _decide(tool: str, path: str, hook=None) -> str:
    result = await (hook or _hook())(
        {"tool_name": tool, "tool_input": {"file_path": path}}, "tid", CTX)
    if result == {}:
        return "allow"
    return result["hookSpecificOutput"]["permissionDecision"]


async def test_a_published_file_is_readable(root):
    path = ch.publish("archive", "contract.txt", data=TEXT, root=root)["path"]
    assert await _decide("Read", path) == "allow"


async def test_the_default_hooks_of_an_agent_admit_it(root):
    # The bundle every agent build resolves when its config names no hooks.
    from config import HooksConfig
    path = ch.publish("archive", "contract.txt", data=TEXT, root=root)["path"]
    matchers = resolve_hooks(HooksConfig(), default_cwd="")["PreToolUse"]
    scope = [m for m in matchers if m.matcher == "Read|Write|Edit"]
    assert len(scope) == 1
    assert await _decide("Read", path, scope[0].hooks[0]) == "allow"
    assert await _decide("Read", root + "/archive", scope[0].hooks[0]) == "deny"


async def test_a_published_file_is_never_writable(root):
    path = ch.publish("archive", "contract.txt", data=TEXT, root=root)["path"]
    assert await _decide("Write", path) == "deny"
    assert await _decide("Edit", path) == "deny"


async def test_nothing_is_readable_before_the_folder_is_provisioned(tmp_path):
    r = str(tmp_path / "handoff")
    ph.provision(r)
    path = ch.publish("archive", "contract.txt", data=TEXT, root=r)["path"]
    assert ph.root() is None
    assert await _decide("Read", path) == "deny"


async def test_the_folder_and_its_directories_are_not_readable(root):
    path = ch.publish("archive", "contract.txt", data=TEXT, root=root)["path"]
    for p in (root, os.path.dirname(os.path.dirname(path)), os.path.dirname(path)):
        assert await _decide("Read", p) == "deny", p


async def test_a_leaf_symlink_to_a_credential_is_denied(root, secret):
    d = _plant(root)
    os.symlink(secret, os.path.join(d, "contract.txt"))
    assert await _decide("Read", os.path.join(d, "contract.txt")) == "deny"


async def test_a_hard_link_to_a_credential_is_denied(root, secret):
    d = _plant(root)
    os.link(secret, os.path.join(d, "contract.txt"))
    assert await _decide("Read", os.path.join(d, "contract.txt")) == "deny"


async def test_a_producer_dir_linked_outside_is_denied(root, tmp_path):
    outside = tmp_path / "outside" / ch.new_id(time.time())
    outside.mkdir(parents=True)
    (outside / "contract.txt").write_bytes(SECRET)
    os.symlink(str(tmp_path / "outside"), os.path.join(root, "archive"))
    path = os.path.join(root, "archive", outside.name, "contract.txt")
    assert await _decide("Read", path) == "deny"


async def test_a_fifo_is_denied(root):
    d = _plant(root)
    os.mkfifo(os.path.join(d, "contract.txt"))
    assert await _decide("Read", os.path.join(d, "contract.txt")) == "deny"


async def test_a_staging_file_is_denied(root):
    d = os.path.join(root, "archive", ch.STAGING_PREFIX + ch.new_id(time.time()))
    os.makedirs(d)
    with open(os.path.join(d, "contract.txt"), "wb") as fh:
        fh.write(TEXT)
    assert await _decide("Read", os.path.join(d, "contract.txt")) == "deny"


async def test_paths_that_resolve_outside_are_denied(root, secret, tmp_path):
    published = ch.publish("archive", "contract.txt", data=TEXT, root=root)["path"]
    twin = str(tmp_path / "handoff-x")
    ph.provision(twin)
    lookalike = ch.publish("archive", "contract.txt", data=TEXT, root=twin)["path"]
    up = os.path.relpath(secret, os.path.dirname(published))
    for p in (secret, lookalike,
              os.path.join(os.path.dirname(published), up),
              os.path.relpath(published, os.getcwd()),
              published + "/x",
              os.path.join(root, "archive", "not-an-id", "contract.txt")):
        assert await _decide("Read", p) == "deny", p


async def test_the_path_is_judged_as_given_not_tidied(root, tmp_path):
    """``<producer>/link/../<id>/<name>`` with ``link`` pointing out of the
    folder opens a file outside it, while its tidied form names a published
    one. The answer follows where the path really leads."""
    id_dir = _plant(root)
    published = os.path.join(id_dir, "a.txt")
    with open(published, "w") as fh:
        fh.write("published")
    producer_dir, the_id = os.path.split(id_dir)
    outside = tmp_path / "elsewhere" / "inner"
    outside.mkdir(parents=True)
    twin = tmp_path / "elsewhere" / the_id
    twin.mkdir()
    (twin / "a.txt").write_text("not published")
    os.symlink(outside, os.path.join(producer_dir, "link"))
    crooked = os.path.join(producer_dir, "link", "..", the_id, "a.txt")
    assert os.path.normpath(crooked) == published
    assert await _decide("Read", published) == "allow"
    with open(crooked) as fh:
        assert fh.read() == "not published"

    assert await _decide("Read", crooked) == "deny"


@pytest.mark.parametrize("path", [
    "/data/handoff/archive/\x00/a.txt",
    "/data/handoff/archive/\ud800/a.txt",
])
async def test_a_path_that_cannot_be_resolved_is_denied(root, path):
    assert ph.is_published_file(path) is False
    assert await _decide("Read", path) == "deny"


async def test_a_path_the_process_may_not_resolve_is_denied(root, monkeypatch):
    published = os.path.join(_plant(root), "a.txt")
    with open(published, "w") as fh:
        fh.write("published")
    assert await _decide("Read", published) == "allow"

    real = os.path.realpath

    def refuse(path, *a, **kw):
        if path == published:
            raise PermissionError(13, "Permission denied", path)
        return real(path, *a, **kw)

    monkeypatch.setattr(ph.os.path, "realpath", refuse)

    assert ph.is_published_file(published) is False
    assert await _decide("Read", published) == "deny"


def test_the_check_agrees_with_capture_on_what_a_published_file_is(root, secret):
    """One judgement, two readers: ``is_published_file`` accepts exactly what
    ``capture`` returns bytes for (size aside)."""
    good = ch.publish("archive", "contract.txt", data=TEXT, root=root)["path"]
    linked = _plant(root)
    os.symlink(secret, os.path.join(linked, "a.txt"))
    hard = _plant(root)
    os.link(secret, os.path.join(hard, "a.txt"))
    cases = [good, secret, root, os.path.dirname(good),
             os.path.join(linked, "a.txt"), os.path.join(hard, "a.txt"),
             os.path.join(root, "archive", "not-an-id", "a.txt")]
    for path in cases:
        try:
            ch.capture(path, root=root)
            captured = True
        except ch.HandoffError:
            captured = False
        assert ph.is_published_file(path) is captured, path
