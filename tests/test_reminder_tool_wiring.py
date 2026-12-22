"""#396 — residents get the reminder tools and lose the session-only ones."""

from __future__ import annotations

import pathlib

import pytest
import yaml

pytestmark = pytest.mark.unit

DEFAULTS = pathlib.Path("casa/rootfs/opt/casa/defaults/agents")

RESIDENTS = ("assistant", "butler", "concierge")

# Session-scoped schedulers and the built-in cloud `schedule` skill. None of
# these can produce anything that survives a restart, and two of them appear
# to succeed — which is the whole of #396.
DENIED = {
    "CronCreate", "CronDelete", "CronList", "Skill(schedule)",
}

# The residents that answer by voice.
VOICE_RESIDENTS = ("butler", "concierge")


def _runtime(role):
    return yaml.safe_load((DEFAULTS / role / "runtime.yaml").read_text())


def test_assistant_can_set_and_cancel_reminders():
    allowed = set(_runtime("assistant")["tools"]["allowed"])
    assert "mcp__casa-framework__set_reminder" in allowed
    assert "mcp__casa-framework__cancel_reminder" in allowed


@pytest.mark.parametrize("role", RESIDENTS)
def test_no_resident_can_reach_a_session_only_scheduler(role):
    """tools.allowed is an AUTO-APPROVE list, not a deny list — which is how
    CronCreate was reachable without ever being listed. tools.disallowed is
    the lever that actually enforces."""
    disallowed = set(_runtime(role)["tools"].get("disallowed") or [])
    assert DENIED <= disallowed, f"{role} is missing {sorted(DENIED - disallowed)}"


@pytest.mark.parametrize("role", ("butler", "concierge"))
def test_only_the_assistant_gets_the_reminder_tools(role):
    """Least privilege: the butler and concierge have no reason to write
    triggers, so denying them the tools keeps the surface honest."""
    allowed = set(_runtime(role)["tools"]["allowed"])
    assert "mcp__casa-framework__set_reminder" not in allowed
    assert "mcp__casa-framework__cancel_reminder" not in allowed


def test_the_assistant_loads_plugin_tools_on_demand():
    """#1822: with ``ToolSearch`` denied the CLI puts the full definition of
    every plugin tool into the conversation, and again after each compaction,
    which left a session with the common plugins no room to work in. The
    schedulers #396 denied it for are denied by name above, and in code for
    every session (``claude_runtime.SELF_SCHEDULING_TOOLS``)."""
    assert "ToolSearch" not in (_runtime("assistant")["tools"].get("disallowed") or [])


@pytest.mark.parametrize("role", VOICE_RESIDENTS)
def test_a_voice_resident_loads_its_tools_up_front(role):
    """A search is one more model call before the first plugin tool, inside
    the time a spoken answer has."""
    assert "ToolSearch" in _runtime(role)["tools"]["disallowed"]
