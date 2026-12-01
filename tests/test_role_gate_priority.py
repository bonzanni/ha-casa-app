"""Tests for tools._effective_caller_role priority flip (E-6).

Pure contextvar manipulation — no SDK, no driver, no fixtures beyond
direct imports.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.asyncio


class TestEffectiveCallerRolePriority:
    async def test_origin_role_used_when_no_execution_role(self):
        """The origin's own role is used when no execution role is stamped."""
        from tools import _effective_caller_role
        import agent as agent_mod

        origin_token = agent_mod.origin_var.set({
            "role": "assistant", "channel": "telegram",
            "chat_id": "c1", "cid": "x", "user_text": "hi",
        })
        try:
            assert _effective_caller_role() == "assistant"
        finally:
            agent_mod.origin_var.reset(origin_token)

    async def test_returns_none_when_neither_set(self):
        """Both unbound → None (caller-side must refuse, not default)."""
        from tools import _effective_caller_role
        import agent as agent_mod

        assert agent_mod.origin_var.get(None) is None
        assert _effective_caller_role() is None
