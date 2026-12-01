"""#1294: a specialist whose role does not grant the shell tool is never
offered it, and one whose role lists or already denies it is unaffected by
the Bash clamp.

The clamp treats any form the role schema admits as declared — a bare
``Bash`` or a scoped ``Bash(<pattern>)`` — and never adds a second denial.
"""
from types import SimpleNamespace

import pytest

import tools


def _options(monkeypatch, allowed, disallowed):
    from config import HooksConfig
    from plugin_registry import ResolutionResult

    monkeypatch.setattr(tools, "_mcp_registry", None)
    cfg = SimpleNamespace(
        role="finance", model="claude-haiku-4-5", system_prompt="You are Alex.",
        tools=SimpleNamespace(allowed=list(allowed), disallowed=list(disallowed),
                              permission_mode="acceptEdits", max_turns=10),
        mcp_server_names=[], hooks=HooksConfig(), cwd="",
    )
    return tools._build_specialist_options(
        cfg, resolution=ResolutionResult(registry_valid=True))


@pytest.mark.parametrize("grant", ["Bash", "Bash(git status:*)", "Bash(*)"])
def test_a_role_that_lists_bash_keeps_it(monkeypatch, grant):
    opts = _options(monkeypatch, ["Read", grant], [])
    assert opts.allowed_tools == ["Read", grant]
    assert opts.disallowed_tools.count("Bash") == 0


def test_a_role_that_denies_bash_denies_it_once(monkeypatch):
    opts = _options(monkeypatch, ["Read"], ["Bash"])
    assert opts.disallowed_tools.count("Bash") == 1
    assert opts.disallowed_tools[0] == "Bash"


def test_a_specialist_whose_role_does_not_list_bash_is_not_offered_it(monkeypatch):
    opts = _options(monkeypatch, ["Read"], [])
    assert "Bash" not in opts.allowed_tools
    assert opts.disallowed_tools.count("Bash") == 1


@pytest.mark.parametrize("malformed", ["Bash(", "Bash(git status\\)"])
def test_a_malformed_scoped_bash_entry_does_not_keep_the_tool(monkeypatch, malformed):
    """The pinned CLI parses neither entry as a Bash rule — ``Bash(`` has no
    closing parenthesis, and in ``Bash(git status\\)`` the closing one is
    escaped — so neither grants Bash, and the clamp must still deny it."""
    opts = _options(monkeypatch, ["Read", malformed], [])
    assert opts.disallowed_tools.count("Bash") == 1
