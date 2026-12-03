"""Every invariant binding under tests/ selects a test pytest collects (#1736).

`scripts/verify_docs.py` checks a binding's shape; only pytest knows whether the node
is a test (naming rules, fixtures, configuration). The conftest records what this
session collected, and this test compares every binding with it. It skips in a session
that collected only part of tests/ — run it with `pytest tests/` (any `-k`/`-m`)."""


def test_every_invariant_binding_selects_a_collected_test(unselectable_invariant_bindings):
    assert unselectable_invariant_bindings == [], (
        "these invariant_tests bindings select no test pytest collects: "
        + ", ".join(unselectable_invariant_bindings)
    )


def test_the_collection_hook_needs_no_yaml():
    """One CI lane runs a single test file with only the test requirements
    installed (no PyYAML). The hook that records collected items runs in every
    session, so loading its module and naming a node must not import yaml."""
    import subprocess
    import sys
    from pathlib import Path

    module = Path(__file__).resolve().parent.parent / "scripts" / "invariant_collection.py"
    probe = (
        "import importlib.util, sys, types\n"
        "sys.modules['yaml'] = None\n"
        f"spec = importlib.util.spec_from_file_location('ic', {str(module)!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        f"item = types.SimpleNamespace(nodeid='tests/test_x.py::test_y', path={str(module.parent.parent / 'tests' / 'test_x.py')!r})\n"
        "assert m.node_key(item) == 'tests/test_x.py::test_y', m.node_key(item)\n"
    )
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
