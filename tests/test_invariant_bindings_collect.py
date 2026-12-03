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
