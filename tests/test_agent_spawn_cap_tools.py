"""#283 — the delegation depth gate reads the bound engagement record.

The gate reads the bound engagement record's origin when the ambient origin
carries no depth (an engagement's turns inherit the parent task's
``origin_var``).
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from config import AgentConfig, DelegateEntry

try:
    from tests.role_artifact_stub import STUB_ROLE_ARTIFACT
except ImportError:
    from role_artifact_stub import STUB_ROLE_ARTIFACT

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]


class TestDepthRecordFallback:
    async def test_depth_gate_reads_bound_record_origin(self, tmp_path):
        """An interactively-engaged specialist's turn carries no ambient
        depth (origin_var is inherited from the parent task), but its bound
        record does — the gate must read it (INV-ENG-004 gap 2)."""
        import agent as agent_mod
        import tools as tools_mod
        from tools import delegate_to_agent, init_tools

        caller_cfg = AgentConfig(role_artifact=STUB_ROLE_ARTIFACT,
                                 role="finance")
        caller_cfg.delegates = [
            DelegateEntry(agent="butler", purpose="p", when="w")]
        init_tools(
            channel_manager=None, bus=None,
            specialist_registry=MagicMock(), mcp_registry=None,
            agent_role_map={"finance": caller_cfg},
        )
        eng = MagicMock()
        eng.origin = {"delegation_depth": 1}
        eng.context_rebuild_pending = False
        origin_token = agent_mod.origin_var.set({
            "role": "finance", "channel": "telegram", "chat_id": "1",
            "user_id": 1, "cid": "abc", "user_text": "x",
        })
        eng_token = tools_mod.engagement_var.set(eng)
        try:
            r = await delegate_to_agent.handler({
                "agent": "butler", "task": "nested", "context": "",
                "mode": "sync",
            })
        finally:
            tools_mod.engagement_var.reset(eng_token)
            agent_mod.origin_var.reset(origin_token)
        payload = json.loads(r["content"][0]["text"])
        assert payload["kind"] == "delegation_depth_exceeded"
