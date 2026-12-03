"""Compare the corpus's invariant test bindings with what pytest itself collected.

`scripts/verify_docs.py` checks a binding structurally: the named node exists in the
file with the shape a pytest id needs. Whether pytest really collects it (its naming
rules, fixtures, the suite's own configuration) is decided only by pytest, so the unit
suites check that too: each suite's conftest records every item it collects, before
any `-k`/`-m`/`--deselect` deselection, and a test asserts that every binding under
that suite's directory selects at least one of them. A session that collected only part
of the directory cannot judge, and the test skips there.

Used by `tests/conftest.py` and `casa_browser/tests/conftest.py`, loaded by file path.
"""
from __future__ import annotations

import functools
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SUITE_ROOTS = ("tests/", "casa_browser/tests/")
"""The directories whose collection a unit-suite test compares bindings with. A binding
outside them would be checked by nobody, so `scripts/verify_docs.py` refuses it."""


def node_key(item) -> str | None:
    """The item's node id with its file named from the repository root.

    pytest names a node relative to its rootdir, which is `casa_browser/` for the
    browser suite; the manifest names test files from the repository root."""
    _, sep, rest = item.nodeid.partition("::")
    rel = _repo_relative(str(item.path))
    if not sep or rel is None:
        return None
    return f"{rel}::{rest}"


@functools.lru_cache(maxsize=None)
def _repo_relative(path: str) -> str | None:
    """Resolved once per test file: a suite collects thousands of items from hundreds."""
    try:
        return Path(path).resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return None


def partial_collection(config, tests_dir: Path) -> str | None:
    """Why this session did not collect the whole of `tests_dir`, or None if it did.

    Decided from the session's inputs: a positional argument naming `tests_dir` or a
    directory above it collects all of it; file or node-id arguments, `--ignore` and
    `--last-failed` collect less. `-k`, `-m` and `--deselect` act after collection,
    when the items are already recorded."""
    if config.getoption("lf", False):
        return "--last-failed collects only the files that failed last"
    if config.getoption("ignore", None) or config.getoption("ignore_glob", None):
        return "--ignore leaves files uncollected"
    base = Path(config.invocation_params.dir)
    for arg in config.args:
        if "::" in arg:
            continue
        target = (base / arg).resolve()
        if target == tests_dir or target in tests_dir.parents:
            return None
    return f"the session collected {config.args}, not the whole of {tests_dir}"


def bindings_under(prefix: str) -> list[str]:
    """Every `invariant_tests` reference whose file lies under `prefix`, in manifest order."""
    docs = REPO_ROOT / "docs"
    refs: list[str] = []
    # Imported here: the collection hook loads this module in every pytest session,
    # and one CI lane runs a single test file with only the test requirements
    # installed, where PyYAML is absent. Only reading the manifests needs it.
    import yaml

    for source in [docs / "manifest.yaml"] + sorted((docs / "manifest.d").glob("*.yaml")):
        for entry in yaml.safe_load(source.read_text()) or []:
            for tests in (entry.get("invariant_tests") or {}).values():
                refs.extend(ref for ref in tests if ref.startswith(prefix))
    return refs


def selects(ref: str, collected: set[str]) -> bool:
    """Whether `pytest <ref>` selects at least one collected item.

    A file selects any item in it; `file::name` selects the item of that id, its
    parametrised cases (`name[…]`) and, for a class, the items inside it (`name::…`)."""
    if "::" not in ref:
        return any(key.startswith(ref + "::") for key in collected)
    return any(
        key == ref or key.startswith(ref + "[") or key.startswith(ref + "::")
        for key in collected
    )


def unselectable(prefix: str, collected: set[str]) -> list[str]:
    return [ref for ref in bindings_under(prefix) if not selects(ref, collected)]
