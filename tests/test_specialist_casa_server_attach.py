"""A specialist build that grants a casa-framework tool in code also mounts
the casa-framework server, whatever the role's own server list says.

A specialist declaring ``mcp_servers: []`` would otherwise receive a
code-granted tool in ``allowed_tools`` with no server exposing it, so the model
would be told it had a tool it could not call. This drives the real
``_build_specialist_options`` with a real ``McpServerRegistry`` and reads the
tools the built server actually lists.
"""
from __future__ import annotations

import pytest

import tools
from config import AgentConfig, CharacterConfig

try:
    from tests.role_artifact_stub import STUB_ROLE_ARTIFACT
except ImportError:  # pragma: no cover
    from role_artifact_stub import STUB_ROLE_ARTIFACT

@pytest.fixture
def bound(monkeypatch):
    from mcp_registry import McpServerRegistry
    import agent_inbox
    monkeypatch.setattr(agent_inbox, "_inboxes", {})
    for name in ("_agent_registry", "_specialist_telemetry", "_channel_manager"):
        monkeypatch.setattr(tools, name, None, raising=False)
    reg = McpServerRegistry()
    reg.register_sdk_factory("casa-framework",
                             lambda _role, grants: tools.create_casa_tools(grants))
    monkeypatch.setattr(tools, "_mcp_registry", reg)


def test_a_code_granted_tool_comes_with_the_server_that_exposes_it(bound):
    """A specialist declaring ``mcp_servers: []`` with no inbox grants still
    gets ``guest_access`` in code, and the server that lists it."""
    from plugin_registry import ResolutionResult
    from test_file_handoff_grants import _listed_tool_names
    cfg = AgentConfig(role_artifact=STUB_ROLE_ARTIFACT, role="mtg", model="x",
                      character=CharacterConfig(name="Judge"), system_prompt="x",
                      kind="specialist")
    cfg.mcp_server_names = []
    opts = tools._build_specialist_options(
        cfg, resolution=ResolutionResult(registry_valid=True, plugins=[]))
    assert "mcp__casa-framework__guest_access" in opts.allowed_tools
    assert "casa-framework" in opts.mcp_servers                  # resolved, not only granted
    assert "guest_access" in _listed_tool_names(opts.mcp_servers["casa-framework"])
    assert cfg.mcp_server_names == []          # the config itself is untouched
