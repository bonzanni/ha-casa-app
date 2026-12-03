"""Every invariant binding under casa_browser/tests/ selects a test pytest collects
(#1736). The twin of Casa's tests/test_invariant_bindings_collect.py, for this suite's
own collection; it skips in a session that collected only part of casa_browser/tests/."""


def test_every_invariant_binding_selects_a_collected_test(unselectable_invariant_bindings):
    assert unselectable_invariant_bindings == [], (
        "these invariant_tests bindings select no test pytest collects: "
        + ", ".join(unselectable_invariant_bindings)
    )
