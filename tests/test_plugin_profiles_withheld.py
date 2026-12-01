"""#1186 — the profile plan names a profile for every plugin a build WITHHOLDS.

A plugin withheld by a build (its secret unresolved at that moment) is not
loaded and not guarded, but the plan still names the profile it gives it: the
live assignment's for the build's target, or, when no live assignment remains,
the prior binding's. An unprofiled live assignment or a prior of none names
nothing; loaded plugins are named as before.
"""
from __future__ import annotations

import pytest

from plugin_registry import reload_snapshot
from plugin_fixtures import entry, mk_artifact, mk_registry

TARGET = "specialist:finance"


def test_profile_plan_records_withheld_profiles_without_guarding_them(tmp_path):
    """The plan's entries, ``loaded`` and guard are unchanged by withheld
    plugins: only ``effective_profiles()`` names them, each with its live
    profile — EVERY withheld plugin, beside the loaded ones (diff round 2,
    Astra S2: a build withholding several plugins)."""
    from hooks import profile_guard_matcher
    from plugin_grants import profile_plan
    from plugin_registry import ResolutionResult, resolve_for
    store = tmp_path / "store"
    entries = []
    for name in ("gmail", "mail2", "mail3"):
        e = entry(name, [TARGET])
        e["profiles"] = {TARGET: "read"}
        mk_artifact(store, name, e["artifact_id"], mcp_servers={name: {}},
                    extra_manifest={"casa": {
                        "provides_tools": [f"mcp__plugin_{name}_{name}__search_emails"],
                        "profiles": {"read": ["search_emails"]}}})
        entries.append(e)
    led = entry("ledger", [TARGET])
    mk_artifact(store, "ledger", led["artifact_id"], mcp_servers={"ledger": {}})
    reload_snapshot(registry_path=mk_registry(tmp_path, [*entries, led]), store_root=store)
    by_name = {rp.name: rp for rp in resolve_for(TARGET).plugins}
    withheld = [by_name["gmail"], by_name["mail2"], by_name["mail3"]]

    empty = ResolutionResult(registry_valid=True, plugins=[], issues=[])
    plan = profile_plan(empty, target=TARGET, withheld=withheld)
    assert plan.entries == () and plan.loaded == () and plan.empty
    assert profile_guard_matcher(plan) is None
    assert plan.effective_profiles() == {"gmail": "read", "mail2": "read", "mail3": "read"}

    mixed = ResolutionResult(registry_valid=True, plugins=[by_name["ledger"]], issues=[])
    plan = profile_plan(mixed, target=TARGET, withheld=withheld)
    assert plan.entries == () and plan.loaded == ("ledger",)
    assert profile_guard_matcher(plan) is None
    assert plan.effective_profiles() == {
        "gmail": "read", "mail2": "read", "mail3": "read", "ledger": None}


# Each withheld plugin's assignment state, independently: (assigned live,
# live profile, prior binding) and the row the plan must record for it.
_STATES = {
    "live-profiled":   (True, "live", "prior", "live"),
    "live-unprofiled": (True, None, "prior", None),
    "gone-prior":      (False, None, "prior", "prior"),
    "gone-none":       (False, None, None, None),
}


@pytest.mark.parametrize("target", [TARGET, "resident:butler"])
def test_every_withheld_plugin_is_decided_on_its_own_state(tmp_path, target):
    """Generalises the multiplicity cases of diff rounds 1–3 (Astra S2 ×3):
    three withheld plugins beside a loaded one, every combination of the four
    states in every position (64 builds). Each plugin's profile names are its
    own (``live<i>``/``prior<i>``), so a plan that reads one plugin's
    assignment or prior for another, skips one, or decides by position
    records a wrong row. A live profile wins over a different prior (diff
    round 4, Astra S2); an unprofiled live assignment, or no assignment with
    no prior, records nothing. Run for a specialist and a resident target
    (diff round 4, Terra S2), so the plan reads the build's own target."""
    import dataclasses
    import itertools
    from plugin_grants import profile_plan
    from plugin_registry import ResolutionResult, resolve_for

    store = tmp_path / "store"
    names = ("pa", "pb", "pc")
    base = {n: entry(n, [target]) for n in (*names, "ledger")}
    for n, e in base.items():
        mk_artifact(store, n, e["artifact_id"], mcp_servers={n: {}})
    reload_snapshot(registry_path=mk_registry(tmp_path, list(base.values())),
                    store_root=store)
    resolved = {rp.name: rp for rp in resolve_for(target).plugins}
    loaded = ResolutionResult(registry_valid=True, plugins=[resolved["ledger"]], issues=[])

    builds = 0
    for combo in itertools.product(_STATES, repeat=len(names)):
        entries, withheld, expected = [base["ledger"]], [], {"ledger": None}
        for i, (n, state) in enumerate(zip(names, combo)):
            assigned, live, prior, want = _STATES[state]
            e = entry(n, [target] if assigned else [])
            if live:
                e["profiles"] = {target: f"{live}{i}"}
            entries.append(e)
            withheld.append(dataclasses.replace(
                resolved[n], profile=f"{prior}{i}" if prior else None))
            if want:
                expected[n] = f"{want}{i}"
        reload_snapshot(registry_path=mk_registry(tmp_path, entries), store_root=store)
        plan = profile_plan(loaded, target=target, withheld=withheld)
        assert plan.effective_profiles() == expected, combo
        assert plan.entries == () and plan.loaded == ("ledger",), combo
        builds += 1
    assert builds == 64

