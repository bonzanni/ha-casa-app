"""The retired interactive mode.

Interactive specialist engagements (``delegate_to_agent(mode='interactive')``)
are retired in favour of the agent's own chat. The shared specialist fixtures
here are imported by other suites."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from config import (
    AgentConfig, CharacterConfig, DelegateEntry, MemoryConfig, SessionConfig,
    ToolsConfig,
)

try:
    from tests.role_artifact_stub import STUB_ROLE_ARTIFACT
except ImportError:
    from role_artifact_stub import STUB_ROLE_ARTIFACT

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]


def _make_assistant_cfg():
    """Caller cfg declaring `finance` as a delegate (spec A1 ACL fixture).

    Mirrors the assistant's real `delegates.yaml`, which declares finance —
    see `casa/rootfs/opt/casa/defaults/agents/assistant/delegates.yaml`.
    """
    cfg = AgentConfig(role_artifact=STUB_ROLE_ARTIFACT, role="assistant")
    cfg.delegates = [DelegateEntry(agent="finance", purpose="p", when="w")]
    return cfg


def _make_alex_cfg():
    cfg = AgentConfig(role_artifact=STUB_ROLE_ARTIFACT, role="finance")
    cfg.character = CharacterConfig(name="Alex", archetype="finance",
                                     card="", prompt="You are Alex.")
    cfg.enabled = True
    cfg.model = "sonnet"
    cfg.tools = ToolsConfig(allowed=["Read", "Write"], disallowed=[],
                            permission_mode="acceptEdits", max_turns=20)
    cfg.mcp_server_names = ["casa-framework"]
    cfg.memory = MemoryConfig(token_budget=0)
    cfg.session = SessionConfig(strategy="ephemeral", idle_timeout=0)
    cfg.channels = []
    cfg.system_prompt = "You are Alex."
    return cfg


class TestInteractiveModeRetired:
    """Interactive specialist engagements are retired: a call that still
    names ``mode='interactive'`` — a model's, or one a stored scheduled prompt
    or trigger brief still asks for — is refused with a typed error that names
    what to do instead, and nothing is launched."""

    def _wire(self, tmp_path):
        from engagement_registry import EngagementRegistry
        from tools import init_tools

        reg = EngagementRegistry(tombstone_path=str(tmp_path / "e.json"))
        tch = MagicMock()
        cm = MagicMock(); cm.get.return_value = tch
        specialist_reg = MagicMock()
        specialist_reg.get.return_value = _make_alex_cfg()
        init_tools(
            channel_manager=cm, bus=MagicMock(),
            specialist_registry=specialist_reg, mcp_registry=MagicMock(),
            trigger_registry=MagicMock(), engagement_registry=reg,
            agent_role_map={"assistant": _make_assistant_cfg(),
                            "finance": _make_alex_cfg()},
        )
        return reg

    @pytest.mark.parametrize("channel", ["telegram", "voice"])
    async def test_an_interactive_delegation_is_refused_and_names_the_alternative(
        self, tmp_path, channel, caplog,
    ):
        import logging
        import agent as agent_mod
        import tools

        reg = self._wire(tmp_path)
        token = agent_mod.origin_var.set({
            "role": "assistant", "channel": channel,
            "chat_id": "c1", "cid": "x", "user_text": "let me talk to Alex",
            "scope": "business",
        })
        try:
            with caplog.at_level(logging.WARNING, logger="tools"):
                res = await tools.delegate_to_agent.handler({
                    "agent": "finance", "task": "Talk Q2 through", "context": "",
                    "mode": "interactive",
                })
        finally:
            agent_mod.origin_var.reset(token)
        payload = json.loads(res["content"][0]["text"])
        assert payload["status"] == "error"
        assert payload["kind"] == "interactive_retired"
        # names the alternative: a sync delegation whose answer the resident
        # tells in her own words, the person carrying on by writing to her
        assert "mode='sync'" in payload["message"]
        assert "in your own words" in payload["message"]
        assert "writing to you" in payload["message"]
        # nothing launched, nothing silently coerced into another mode
        assert reg.active_and_idle() == []
        assert not [r for r in caplog.records if "unrecognised mode" in r.getMessage()]

    async def test_the_schema_lets_a_stale_call_reach_the_refusal(self):
        """The SDK validates arguments against the input schema before the
        handler runs, and a value outside the enum would come back as a bare
        validation error that names no alternative. The retired value stays
        admitted so the handler's refusal is what the model reads, and the
        schema itself says it is retired."""
        import jsonschema
        import tools

        schema = tools.delegate_to_agent.input_schema
        jsonschema.validate(
            instance={"agent": "finance", "task": "t", "context": "",
                      "mode": "interactive"},
            schema=schema)
        assert "retired" in schema["properties"]["mode"]["description"]

