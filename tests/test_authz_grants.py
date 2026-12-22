"""Tests for authz_grants.py — canonical argument JSON + the single-use,
TTL-bound GrantStore (A:§3.3, §3.6), plus the casa_core.py hourly sweep
wiring.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from pathlib import Path

import pytest

import authz_grants

from authz_grants import (
    DEFAULT_GRANT_TTL_S,
    GRANTS,
    ChallengeCoordinator,
    ChallengeHandle,
    GrantKey,
    GrantStore,
    _CHALLENGE_MAX_CHARS,
    _challenge_retired_text,
    _undeclared_args,
    canonical_args_hash,
    canonical_args_json,
    render_challenge_message,
    short_tool_name,
)


# ---------------------------------------------------------------------------
# canonical_args_json (A:§3.6)
# ---------------------------------------------------------------------------


class TestCanonicalArgsJson:
    def test_keys_are_sorted(self):
        assert canonical_args_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'

    def test_nested_dict_keys_are_sorted(self):
        assert (
            canonical_args_json({"b": 1, "a": {"z": 1, "y": 2}})
            == '{"a":{"y":2,"z":1},"b":1}'
        )

    def test_separators_are_compact_no_spaces(self):
        out = canonical_args_json({"a": 1, "b": 2})
        assert " " not in out

    def test_unicode_is_not_escaped(self):
        out = canonical_args_json({"name": "héllo wörld", "emoji": "\U0001F389"})
        assert out == '{"emoji":"\U0001F389","name":"héllo wörld"}'
        assert "\\u" not in out

    def test_list_order_is_preserved_not_sorted(self):
        assert canonical_args_json({"a": [3, 1, 2]}) == '{"a":[3,1,2]}'

    def test_list_of_dicts_each_dict_sorted(self):
        out = canonical_args_json({"a": [{"b": 1, "a": 2}]})
        assert out == '{"a":[{"a":2,"b":1}]}'

    def test_exact_string_shared_prefix_inputs_differ(self):
        a = canonical_args_json({"invoice_id": "INV-1"})
        b = canonical_args_json({"invoice_id": "INV-10"})
        assert a != b
        assert a == '{"invoice_id":"INV-1"}'
        assert b == '{"invoice_id":"INV-10"}'

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_raises_valueerror_on_non_finite_float(self, bad):
        with pytest.raises(ValueError):
            canonical_args_json({"amount": bad})

    def test_raises_valueerror_on_unserializable_value(self):
        with pytest.raises(ValueError):
            canonical_args_json({"tags": {1, 2, 3}})

    def test_unserializable_error_message_is_clear(self):
        with pytest.raises(ValueError, match="not JSON-serializable"):
            canonical_args_json({"tags": {1, 2, 3}})


# ---------------------------------------------------------------------------
# canonical_args_hash
# ---------------------------------------------------------------------------


class TestCanonicalArgsHash:
    def test_is_sha256_hexdigest(self):
        h = canonical_args_hash({"a": 1})
        assert len(h) == 64
        assert re.fullmatch(r"[0-9a-f]{64}", h)

    def test_stable_for_same_input(self):
        assert canonical_args_hash({"a": 1, "b": 2}) == canonical_args_hash(
            {"b": 2, "a": 1}
        )

    def test_distinct_for_shared_prefix_inputs(self):
        h1 = canonical_args_hash({"invoice_id": "INV-1"})
        h2 = canonical_args_hash({"invoice_id": "INV-10"})
        assert h1 != h2

    def test_raises_valueerror_on_non_finite_float(self):
        with pytest.raises(ValueError):
            canonical_args_hash({"amount": float("nan")})


# ---------------------------------------------------------------------------
# GrantKey
# ---------------------------------------------------------------------------


def _key(**overrides) -> GrantKey:
    base = dict(
        operator_id=1,
        bot_id=111,
        chat_id=100,
        enforcement_role="finance",
        artifact_id="artifact-abc",
        tool_name="invoice_reset",
        args_hash="deadbeef",
    )
    base.update(overrides)
    return GrantKey(**base)


class TestGrantKey:
    def test_frozen_and_hashable(self):
        k1 = _key()
        k2 = _key()
        assert k1 == k2
        assert hash(k1) == hash(k2)
        assert {k1: "x"}[k2] == "x"

    def test_distinct_field_differs(self):
        assert _key() != _key(tool_name="other_tool")

    def test_the_bot_is_part_of_the_key(self):
        assert _key(bot_id=111) != _key(bot_id=222)

    @pytest.mark.parametrize("bot", ["casa", None, True, 0, "111"])
    def test_a_key_refuses_anything_but_a_bot_id(self, bot):
        from channels.tg_address import AddressError
        with pytest.raises(AddressError):
            _key(bot_id=bot)


# ---------------------------------------------------------------------------
# GrantStore
# ---------------------------------------------------------------------------


class _FakeClock:
    """Injectable monotonic-like clock for TTL tests."""

    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class TestGrantStoreMintConsume:
    def test_consume_without_mint_is_false(self):
        store = GrantStore(_now=_FakeClock())
        assert store.consume(_key()) is False

    def test_mint_then_consume_is_true_then_false(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        key = _key()
        store.mint(key)
        assert store.consume(key) is True
        assert store.consume(key) is False

    def test_default_ttl_matches_module_constant(self):
        assert DEFAULT_GRANT_TTL_S == 300.0

    def test_mint_expires_after_ttl_via_injected_clock(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        key = _key()
        store.mint(key, ttl_s=10.0)
        clock.advance(10.0)  # exactly at expiry -> expired
        assert store.consume(key) is False

    def test_mint_not_yet_expired_still_consumable(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        key = _key()
        store.mint(key, ttl_s=10.0)
        clock.advance(9.999)
        assert store.consume(key) is True

    def test_mint_uses_default_ttl_when_unspecified(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        key = _key()
        store.mint(key)
        clock.advance(DEFAULT_GRANT_TTL_S - 1)
        assert store.consume(key) is True

    def test_mint_replaces_existing_grant_resets_used(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        key = _key()
        store.mint(key)
        assert store.consume(key) is True
        assert store.consume(key) is False
        store.mint(key)  # replace -> fresh, unused grant
        assert store.consume(key) is True

    def test_mint_replaces_expired_grant_with_fresh_one(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        key = _key()
        store.mint(key, ttl_s=5.0)
        clock.advance(10.0)
        assert store.consume(key) is False  # expired
        store.mint(key, ttl_s=5.0)
        assert store.consume(key) is True


class TestGrantStorePurges:
    def test_purge_chat_removes_only_matching_returns_count(self):
        store = GrantStore(_now=_FakeClock())
        k1 = _key(chat_id=100)
        k2 = _key(chat_id=100, tool_name="other_tool")
        k3 = _key(chat_id=200)
        for k in (k1, k2, k3):
            store.mint(k)
        assert store.purge_chat(111, 100) == 2
        assert store.consume(k1) is False
        assert store.consume(k2) is False
        assert store.consume(k3) is True

    def test_purge_chat_leaves_another_bots_chat_with_the_operator(self):
        # The operator's chats with two bots share the chat id: /new on one
        # bot must not void an approval given on the other.
        store = GrantStore(_now=_FakeClock())
        mine = _key(bot_id=111, chat_id=100)
        other = _key(bot_id=222, chat_id=100)
        store.mint(mine)
        store.mint(other)
        assert store.purge_chat(222, 100) == 1
        assert store.consume(other) is False
        assert store.consume(mine) is True

    def test_purge_role_removes_only_matching_returns_count(self):
        store = GrantStore(_now=_FakeClock())
        k1 = _key(enforcement_role="finance")
        k2 = _key(enforcement_role="finance", tool_name="other_tool")
        k3 = _key(enforcement_role="ops")
        for k in (k1, k2, k3):
            store.mint(k)
        assert store.purge_role("finance") == 2
        assert store.consume(k1) is False
        assert store.consume(k2) is False
        assert store.consume(k3) is True

    def test_purge_artifact_removes_only_matching_returns_count(self):
        store = GrantStore(_now=_FakeClock())
        k1 = _key(artifact_id="artifact-abc")
        k2 = _key(artifact_id="artifact-abc", tool_name="other_tool")
        k3 = _key(artifact_id="artifact-xyz")
        for k in (k1, k2, k3):
            store.mint(k)
        assert store.purge_artifact("artifact-abc") == 2
        assert store.consume(k1) is False
        assert store.consume(k2) is False
        assert store.consume(k3) is True

    def test_purge_on_empty_store_returns_zero(self):
        store = GrantStore(_now=_FakeClock())
        assert store.purge_chat(111, 1) == 0
        assert store.purge_role("x") == 0
        assert store.purge_artifact("y") == 0


class TestGrantStoreSweep:
    def test_sweep_drops_only_expired(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        expired_key = _key(tool_name="expired_tool")
        live_key = _key(tool_name="live_tool")
        store.mint(expired_key, ttl_s=5.0)
        store.mint(live_key, ttl_s=100.0)
        clock.advance(10.0)  # expired_key is now past TTL, live_key is not
        removed = store.sweep()
        assert removed == 1
        assert store.consume(expired_key) is False
        assert store.consume(live_key) is True

    def test_sweep_returns_zero_when_nothing_expired(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        store.mint(_key(), ttl_s=100.0)
        assert store.sweep() == 0

    def test_sweep_does_not_remove_consumed_but_unexpired_grant(self):
        clock = _FakeClock()
        store = GrantStore(_now=clock)
        key = _key()
        store.mint(key, ttl_s=100.0)
        assert store.consume(key) is True
        assert store.sweep() == 0


class TestGrantStoreRealThreadConcurrency:
    def test_exactly_one_thread_consumes(self):
        """r1-B6: N real threads behind a barrier all consume the SAME
        grant concurrently — the store's lock must serialize compare-and-
        mark so exactly one thread sees True."""
        store = GrantStore()  # real clock: default time.monotonic
        key = _key()
        store.mint(key, ttl_s=60.0)

        n = 32
        barrier = threading.Barrier(n)
        results: list[bool] = []
        results_lock = threading.Lock()

        def worker():
            barrier.wait()
            r = store.consume(key)
            with results_lock:
                results.append(r)

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(results) == n
        assert results.count(True) == 1
        assert results.count(False) == n - 1


def test_grants_singleton_is_a_grant_store():
    assert isinstance(GRANTS, GrantStore)


# ---------------------------------------------------------------------------
# casa_core.py wiring: the hourly _authz_grant_sweep job
# ---------------------------------------------------------------------------


def test_authz_grant_sweep_calls_grants_sweep(monkeypatch):
    import casa_core

    calls: list[str] = []

    class _FakeStore:
        def sweep(self) -> int:
            calls.append("swept")
            return 2

    monkeypatch.setattr(casa_core, "GRANTS", _FakeStore())
    asyncio.run(casa_core._authz_grant_sweep())
    assert calls == ["swept"]


def test_authz_grant_sweep_survives_store_exception(monkeypatch):
    """A sweep failure must not kill the shared scheduler job (same
    contract as every other sweep in this file)."""
    import casa_core

    class _BrokenStore:
        def sweep(self) -> int:
            raise RuntimeError("boom")

    monkeypatch.setattr(casa_core, "GRANTS", _BrokenStore())
    asyncio.run(casa_core._authz_grant_sweep())  # must not raise


def test_authz_grant_sweep_is_a_coroutine_function():
    import casa_core

    assert asyncio.iscoroutinefunction(casa_core._authz_grant_sweep)


_CASA_CORE_SRC = (
    Path(__file__).resolve().parent.parent
    / "casa"
    / "rootfs"
    / "opt"
    / "casa"
    / "casa_core.py"
)


def test_authz_grant_sweep_registered_hourly():
    """Static wiring guard, mirroring test_scheduled_sweeper_jobs.py: the
    new job must be registered as an hourly interval job, using the
    coroutine function directly (never a sync lambda wrapper — the
    v0.13.0 regression this file's sibling test guards against)."""
    text = _CASA_CORE_SRC.read_text(encoding="utf-8")

    m = re.search(
        r"scheduler\.add_job\(\s*_authz_grant_sweep,(?P<kwargs>.*?)\)",
        text,
        re.S,
    )
    assert m, (
        "casa_core.py must register _authz_grant_sweep with "
        "scheduler.add_job(_authz_grant_sweep, ...)"
    )
    kwargs = m.group("kwargs")
    assert re.search(r"trigger\s*=\s*\"interval\"", kwargs), (
        "_authz_grant_sweep must be an interval job"
    )
    assert re.search(r"hours\s*=\s*1\b", kwargs), (
        "_authz_grant_sweep must run hourly (hours=1)"
    )
    assert re.search(r'id\s*=\s*"authz_grant_sweep"', kwargs)

    # _authz_grant_sweep is not defined as a sync lambda.
    assert not re.search(r"lambda:\s*asyncio\.create_task\(\s*_authz_grant_sweep", text)


# ===========================================================================
# W1 — humanized approval copy (generic templates)
# ===========================================================================


class TestShortToolName:
    def test_mcp_namespaced_name_returns_segment_after_last_dunder(self):
        assert (
            short_tool_name("mcp__plugin_lantern-invoice_finance__invoice_reset")
            == "invoice_reset"
        )

    def test_plain_name_without_dunder_is_unchanged(self):
        assert short_tool_name("invoice_reset") == "invoice_reset"

    def test_name_with_exactly_one_dunder_returns_segment_after_it(self):
        assert short_tool_name("foo__bar") == "bar"

    def test_multiple_dunders_uses_the_last_one(self):
        assert short_tool_name("a__b__c__d") == "d"


class TestRenderChallengeMessage:
    def test_header_names_display_role_and_short_tool_name(self):
        text = render_challenge_message(
            tool_name="mcp__plugin_p_s__invoice_reset",
            enforcement_role="finance",
            canonical_json='{"id":"INV-1"}', display_name="Alex",
        )
        assert "Alex (finance) wants to run invoice_reset" in text
        assert text.startswith("\U0001F510 Approval needed")

    def test_no_display_name_falls_back_to_role_in_both_parens(self):
        """Legacy/absent display name ⇒ the render-time guard substitutes the
        role string, giving ``{role} ({role})`` (Part 2 fallback proof)."""
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json="{}",
        )
        assert "finance (finance) wants to run invoice_reset" in text

    def test_canonical_json_embedded_verbatim_in_fenced_block(self):
        canonical = '{"amount":10,"id":"INV-1"}'
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=canonical,
        )
        assert f"```\n{canonical}\n```" in text

    def test_full_tool_id_present_verbatim_even_when_mcp_namespaced(self):
        full = "mcp__plugin_lantern-invoice_finance__invoice_reset"
        text = render_challenge_message(
            tool_name=full, enforcement_role="finance",
            canonical_json='{"id":"INV-1"}',
        )
        assert f"Tool id: {full}" in text

    def test_plain_tool_name_short_and_full_are_identical_but_both_present(self):
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json="{}", display_name="Alex",
        )
        assert "Alex (finance) wants to run invoice_reset" in text
        assert "Tool id: invoice_reset" in text

    def test_size_gate_measures_the_rendered_string(self):
        """B8/size-gate: overflow is still refused, and the ceiling applies
        to the FULL rendered message (short header + full args + full tool
        id), not just the args."""
        huge = '{"blob":"' + "x" * 4000 + '"}'
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=huge,
        )
        assert len(text) > _CHALLENGE_MAX_CHARS

    def test_fallback_form_is_exact_pinned_string(self):
        """Pinned fallback challenge (no/failed summary), byte for byte."""
        text = render_challenge_message(
            tool_name="mcp__plugin_p_s__invoice_reset",
            enforcement_role="finance", canonical_json='{"id":"INV-1"}',
            display_name="Alex",
        )
        assert text == (
            "\U0001F510 Approval needed\n\n"
            "Alex (finance) wants to run invoice_reset with EXACTLY these "
            "arguments:\n\n"
            "```\n{\"id\":\"INV-1\"}\n```\n"
            "Tool id: mcp__plugin_p_s__invoice_reset"
        )

    def test_summarized_form_is_exact_pinned_string(self):
        """Pinned summarized challenge, byte for byte."""
        text = render_challenge_message(
            tool_name="mcp__plugin_p_s__invoice_reset",
            enforcement_role="finance", canonical_json='{"period":"2025-05"}',
            summary="Delete the invoice draft for {period}",
            display_name="Alex",
        )
        assert text == (
            "\U0001F510 Approval needed\n\n"
            "Alex (finance) wants to: Delete the invoice draft for 2025-05\n\n"
            "Exact action (binding):\n"
            "```\n{\"period\":\"2025-05\"}\n```\n"
            "Tool id: mcp__plugin_p_s__invoice_reset"
        )

    def test_no_parse_mode_no_escaping_markdown_metachars_pass_through(self):
        """No parse_mode is used: the renderer must NOT HTML/Markdown-escape.
        A canonical block with backticks/underscores/asterisks stays verbatim
        (the challenge is posted without parse_mode — pinned here)."""
        canonical = '{"note":"a_*b*_ `c`"}'
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=canonical, display_name="Alex",
        )
        assert canonical in text
        assert "&" not in text  # no HTML entity escaping
        assert "\\" not in text  # no Markdown backslash escaping


class TestSummaryInterpolationFailSafe:
    """The literal substitutor is deliberately NOT ``str.format``: any brace
    syntax other than a bare ``{identifier}`` — or any unresolved / non-scalar
    / unsafe / brace-bearing value — falls back to the v0.77 headline. Each
    fail class is pinned by asserting the SUMMARIZED wording is absent."""

    def _render(self, summary, canonical='{"x":"y"}'):
        return render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=canonical, summary=summary, display_name="Alex",
        )

    def _is_summarized(self, text):
        return "wants to: " in text and "Exact action (binding):" in text

    def test_happy_path_interpolates(self):
        text = self._render("do {x}")
        assert self._is_summarized(text)
        assert "wants to: do y" in text

    def test_missing_key_falls_back(self):
        assert not self._is_summarized(self._render("do {absent}"))

    def test_non_scalar_value_falls_back(self):
        assert not self._is_summarized(
            self._render("do {x}", canonical='{"x":{"n":1}}'))

    def test_conversion_bang_r_falls_back(self):
        assert not self._is_summarized(self._render("do {x!r}"))

    def test_format_spec_falls_back(self):
        assert not self._is_summarized(self._render("do {x:>10}"))

    def test_indexing_falls_back(self):
        assert not self._is_summarized(self._render("do {x[0]}"))

    def test_attribute_access_falls_back(self):
        assert not self._is_summarized(self._render("do {x.y}"))

    def test_nested_braces_fall_back(self):
        assert not self._is_summarized(self._render("do {a{x}}"))

    def test_unmatched_open_brace_falls_back(self):
        assert not self._is_summarized(self._render("do {x"))

    def test_unmatched_close_brace_falls_back(self):
        assert not self._is_summarized(self._render("do x}"))

    def test_escaped_double_brace_falls_back(self):
        assert not self._is_summarized(self._render("do {{x}}"))

    def test_interpolated_value_with_open_brace_falls_back(self):
        assert not self._is_summarized(
            self._render("do {x}", canonical='{"x":"a{b"}'))

    def test_interpolated_value_with_close_brace_falls_back(self):
        assert not self._is_summarized(
            self._render("do {x}", canonical='{"x":"a}b"}'))

    def test_unsafe_unicode_interpolated_value_falls_back(self):
        # U+2028 line separator in the arg value (built via json.dumps so
        # no raw control/bidi glyph lives in the test source).
        canonical = json.dumps({"x": "a" + chr(0x2028) + "b"},
                               ensure_ascii=False, separators=(",", ":"))
        assert not self._is_summarized(self._render("do {x}", canonical=canonical))

    def test_bool_renders_true_false_lowercase(self):
        text = self._render("flag {x}", canonical='{"x":true}')
        assert "wants to: flag true" in text
        text2 = self._render("flag {x}", canonical='{"x":false}')
        assert "wants to: flag false" in text2

    def test_int_value_renders_matching_canonical(self):
        text = self._render("n {x}", canonical='{"x":10}')
        assert "wants to: n 10" in text

    def test_string_value_exactly_80_untouched(self):
        v = "a" * 80
        text = self._render("v {x}", canonical=f'{{"x":"{v}"}}')
        assert f"wants to: v {v}" in text  # no ellipsis

    def test_string_value_81_ellipsized_to_77_plus_ellipsis(self):
        v = "a" * 81
        text = self._render("v {x}", canonical=f'{{"x":"{v}"}}')
        assert f"wants to: v {'a' * 77}…" in text


class TestSummaryTemplateUnsafeUnicodeFallback:
    """A template carrying an UNSAFE-TEXT codepoint is refused at install time
    (W1); should one still reach the renderer, each disjoint UNSAFE-TEXT group
    makes interpolation fall back rather than emit a control/bidi glyph."""

    def _summarized(self, template):
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json='{"x":"y"}', summary=template, display_name="Alex",
        )
        return "wants to: " in text and "Exact action (binding):" in text

    def test_c0_control_template_falls_back(self):
        assert not self._summarized("do \x01 {x}")

    def test_c1_control_template_falls_back(self):
        assert not self._summarized("do \x85 {x}")

    def test_u2028_line_separator_template_falls_back(self):
        assert not self._summarized("do " + chr(0x2028) + " {x}")

    def test_u2029_paragraph_separator_template_falls_back(self):
        assert not self._summarized("do " + chr(0x2029) + " {x}")

    def test_u061c_arabic_letter_mark_template_falls_back(self):
        assert not self._summarized("do " + chr(0x61c) + " {x}")

    def test_u200e_lrm_template_falls_back(self):
        assert not self._summarized("do " + chr(0x200e) + " {x}")

    def test_u202e_bidi_override_template_falls_back(self):
        assert not self._summarized("do " + chr(0x202e) + " {x}")

    def test_u2066_bidi_isolate_template_falls_back(self):
        assert not self._summarized("do " + chr(0x2066) + " {x}")


class TestDisplayNameRenderGuard:
    def _render(self, display_name):
        return render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json="{}", display_name=display_name,
        )

    def test_name_present_used_verbatim(self):
        assert "Alex (finance)" in self._render("Alex")

    def test_empty_name_falls_back_to_role(self):
        assert "finance (finance)" in self._render("")

    def test_none_name_falls_back_to_role(self):
        assert "finance (finance)" in self._render(None)

    def test_unsafe_name_falls_back_to_role(self):
        assert "finance (finance)" in self._render("Al" + chr(0x202E) + "ex")

    def test_length_64_accepted(self):
        name = "N" * 64
        assert f"{name} (finance)" in self._render(name)

    def test_length_65_falls_back(self):
        assert "finance (finance)" in self._render("N" * 65)


class TestChallengeRetiredText:
    _ACTION = "send an email to anna@example.com"

    def test_an_expiry_names_the_cards_action(self):
        text = _challenge_retired_text(self._ACTION, "no_answer", None)
        assert text == (
            "⌛ Expired — the request to send an email to anna@example.com "
            "was not approved in time."
        )

    def test_an_expiry_of_a_fallback_card_says_this_request(self):
        assert _challenge_retired_text("", "no_answer", None) == (
            "⌛ Expired — this request was not approved in time."
        )

    def test_a_withdrawn_challenge_does_not_claim_it_timed_out(self):
        """#933 — `cancel_matching` retires a challenge when the tool that
        raised it is removed or its ack revoked. Saying it was not approved in
        time is false, and the operator who withdrew it is the one reading."""
        assert _challenge_retired_text(
            self._ACTION, "cancelled", "challenge_cancelled") == (
            "🚫 Withdrawn — the request to send an email to anna@example.com "
            "was withdrawn before you answered."
        )
        assert _challenge_retired_text(
            "", "cancelled", "challenge_cancelled") == (
            "🚫 Withdrawn — this request was withdrawn before you answered."
        )

    def test_other_reasons_keep_their_label_and_clause(self):
        assert _challenge_retired_text(
            self._ACTION, "cancelled", "new_session") == (
            "🚫 Cancelled — the request to send an email to anna@example.com "
            "was cancelled by /new."
        )

    def test_the_authz_wording_leaves_the_other_lanes_alone(self):
        import ask_retirement
        assert ask_retirement.retirement_headline(
            "x", "cancelled", "challenge_cancelled") == (
            "🚫 Withdrawn — x was withdrawn before it was answered"
        )

    def test_an_unrecognised_reason_falls_back_to_a_plain_cancellation(self):
        assert _challenge_retired_text(
            self._ACTION, "cancelled", "a_reason_nobody_has_mapped") == (
            "🚫 Cancelled — the request to send an email to anna@example.com "
            "was cancelled."
        )


# ===========================================================================
# ChallengeCoordinator (Task 5, A:§3.4) — atomic challenge registration, an
# async-settled setup driver, two-latch cleanup, the authz finish hook, and
# the pinned shutdown drain.
# ===========================================================================


class _FakeChannel:
    """Records every post/edit/dispatch the coordinator drives, and can be
    configured to block, fail, or raise on demand.

    ``post_dm_keyboard`` optionally awaits ``post_gate`` first so a test can
    hold the setup driver mid-post and race a timeout / cancel / caller
    cancellation against it. ``log`` is a shared ordered event trace used by
    the mint-before-dispatch ordering test."""

    def __init__(self, *, log: list | None = None) -> None:
        self.posts: list = []
        self.post_entities: list = []
        self.edits: list = []
        self.edit_literals: list = []
        self.dispatches: list = []
        self.post_result: int | None = 55
        self.post_raises = False
        self.post_gate: asyncio.Event | None = None
        self.dispatch_result = True
        self.edit_raises = False
        self.log = log if log is not None else []

    async def post_dm_keyboard(self, *, chat_id, request_id, text, options,
                               entities=None):
        self.posts.append((chat_id, request_id, text, tuple(options)))
        self.post_entities.append(entities)
        if self.post_gate is not None:
            await self.post_gate.wait()
        if self.post_raises:
            raise RuntimeError("post boom")
        return self.post_result

    async def edit_dm_message(self, chat_id, message_id, text, literal=False):
        self.edits.append((chat_id, message_id, text))
        self.edit_literals.append(literal)
        self.log.append(("edit", text))
        if self.edit_raises:
            raise RuntimeError("edit boom")
        return True

    async def _dispatch_button_continuation(
        self, *, chat_id, user_id, target_role, request_id, text,
    ):
        self.dispatches.append(
            dict(chat_id=chat_id, user_id=user_id, target_role=target_role,
                 request_id=request_id, text=text)
        )
        self.log.append(("dispatch", text))
        return self.dispatch_result


class _SpyGrants:
    """A GrantStore stand-in that records mint order into a shared log while
    still behaving like a real single-use store for consume()."""

    def __init__(self, log: list) -> None:
        self._log = log
        self._real = GrantStore()

    def mint(self, key, **kw):
        self._log.append(("mint", key))
        self._real.mint(key, **kw)

    def consume(self, key):
        return self._real.consume(key)


# A valid model reply for the approval card (replaces ``approval_card._ask``
# where a test wants the model-written card rather than Casa's own).
_CARD_REPLY = json.dumps({
    "action": "reset invoice INV-1",
    "summary": "Clears the draft so it can be issued again.",
    "lines": [{"label": "Invoice", "value": "INV-1", "sensitive": False},
              {"label": "Amount", "value": "10", "sensitive": False}],
})


def _fresh_env(monkeypatch, *, ttl=None, log=None):
    """A fresh broker (monkeypatched into the singleton slot the coordinator
    resolves at call time), a fresh coordinator, and a fake channel."""
    import verdict_broker

    broker = verdict_broker.VerdictBroker()
    monkeypatch.setattr(verdict_broker, "BROKER", broker)
    if ttl is not None:
        import authz_grants
        monkeypatch.setattr(authz_grants, "_CHALLENGE_TTL_S", ttl)
    coord = ChallengeCoordinator()
    channel = _FakeChannel(log=log)
    return broker, coord, channel


def _create(coord, channel, key=None, *, chat_id=100, operator_id=7,
            target_role="finance-full", tool_name="invoice_reset",
            canonical_json='{"amount":10,"id":"INV-1"}',
            enforcement_role="finance", summary=None, display_name=None,
            grants=None, plugin=""):
    if key is None:
        key = _key(chat_id=chat_id, enforcement_role=enforcement_role,
                   tool_name=tool_name, args_hash=canonical_args_hash({"x": 1}))
    handle = coord.get_or_create(
        key, chat_id=chat_id, operator_id=operator_id, target_role=target_role,
        tool_name=tool_name, canonical_json=canonical_json,
        enforcement_role=enforcement_role, channel=channel,
        summary=summary, display_name=display_name,
        grants=GrantStore() if grants is None else grants,
        plugin=plugin,
    )
    return key, handle


async def _settle(n: int = 6):
    for _ in range(n):
        await asyncio.sleep(0)


def _tap(broker, ch, idx, *, actor=7, run_sync_step=True):
    """Replicate the telegram callback's claim → commit → (immediate) sync
    step ordering, without any await between commit and the sync step."""
    claim = broker.claim(
        namespace="resident_ask", scope=ch.scope, request_id=ch.rid,
        option_index=idx, actor_id=actor,
    )
    assert not isinstance(claim, str), f"claim rejected: {claim}"
    assert broker.commit(claim) is True
    if run_sync_step:
        step = ch.req.meta.get("on_commit_sync")
        if step is not None:
            step(idx)


class TestChallengeAtomicRegistration:
    async def test_concurrent_hook_coroutines_one_record_one_keyboard(
        self, monkeypatch,
    ):
        """r2-B2 production shape: many hook coroutines racing the SAME key on
        ONE loop → exactly ONE broker record and ONE keyboard; exactly one
        handle reports created=True."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key = _key()

        results: list[ChallengeHandle] = []

        async def hook():
            _k, handle = _create(coord, channel, key)
            results.append(handle)
            await handle.settled_post()

        await asyncio.gather(*[hook() for _ in range(16)])
        await _settle()

        assert sum(1 for h in results if h.created) == 1
        assert sum(1 for h in results if not h.created) == 15
        # exactly ONE live broker record (still pending — nobody answered)
        assert broker.pending(namespace="resident_ask", scope="authz:111:100") == \
            [coord._entries[key].rid]
        # exactly one keyboard was ever posted
        assert len(channel.posts) == 1

    async def test_refused_when_oversized_no_entry_no_keyboard(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        huge = '{"blob":"' + "x" * 4000 + '"}'
        key, handle = _create(coord, channel, canonical_json=huge)
        await _settle()

        assert handle.created is True
        assert handle.refused == "args_too_large"
        assert key not in coord._entries
        assert channel.posts == []
        assert broker.pending(namespace="resident_ask", scope="authz:111:100") == []

    async def test_registration_is_synchronous_before_first_turn(
        self, monkeypatch,
    ):
        """r4-B2/r5-B1: the broker request exists the moment get_or_create
        returns — BEFORE the driver's first event-loop turn — so /new /
        shutdown always see a cancellable record."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        # No await yet: the record must already be live and cancellable.
        assert broker.pending(namespace="resident_ask", scope="authz:111:100") == \
            [coord._entries[key].rid]
        assert channel.posts == []  # the driver has not run its first turn
        await handle.settled_post()

    async def test_posted_text_is_the_model_written_card(self, monkeypatch):
        """Wiring check: the ACTUAL posted keyboard text is exactly the card
        the model wrote, rendered by ``approval_card.render_card`` for the
        current display name, posted with Casa's bold entities — no other
        template lives inside ``get_or_create``. The card carries no tool id
        and no raw canonical JSON."""
        import approval_card

        replies = []

        async def _ask(system, user):
            replies.append(user)
            return _CARD_REPLY

        monkeypatch.setattr(approval_card, "_ask", _ask)
        broker, coord, channel = _fresh_env(monkeypatch)
        canonical = '{"amount":10,"id":"INV-1"}'
        tool = "mcp__plugin_lantern-invoice_finance__invoice_reset"
        key, handle = _create(
            coord, channel, tool_name=tool,
            enforcement_role="finance", canonical_json=canonical,
            summary="reset invoice {id}", display_name="Alex",
            plugin="lantern-invoice",
        )
        assert await handle.settled_post() == "posted"
        assert len(replies) == 1
        card = approval_card.card_from_reply(_CARD_REPLY, who="Alex")
        text, entities = approval_card.render_card(card)
        # Nothing was listed for the tool: Casa's unchecked line closes the card.
        text += "\n⚠️ " + authz_grants.UNCHECKED_NOTE
        assert len(channel.posts) == 1
        assert channel.posts[0][2] == text
        assert text.startswith("🔐 Allow Alex to reset invoice INV-1?")
        assert channel.post_entities[0] == entities
        assert "mcp__" not in text
        assert canonical not in text and "{" not in text

    async def test_tool_card_names_the_plugin_in_the_fallback_title(
        self, monkeypatch,
    ):
        """No model card (the call fails) ⇒ Casa's own card, titled with the
        display name, the declared tool and the plugin, one line per argument;
        never the full tool id or the canonical JSON."""
        broker, coord, channel = _fresh_env(monkeypatch)
        canonical = '{"amount":10,"id":"INV-1"}'
        key, handle = _create(
            coord, channel,
            tool_name="mcp__plugin_lantern-invoice_finance__invoice_reset",
            canonical_json=canonical, display_name="Alex",
            plugin="lantern-invoice",
        )
        assert await handle.settled_post() == "posted"
        assert len(channel.posts) == 1
        text = channel.posts[0][2]
        assert text == (
            "🔐 Allow Alex to use invoice_reset (lantern-invoice)?\n\n"
            "Amount: 10\n"
            "Id: INV-1\n"
            "⚠️ " + authz_grants.UNCHECKED_NOTE
        )
        assert channel.posts[0][3] == ("Approve", "Deny")
        assert "mcp__" not in text and canonical not in text

    async def test_a_call_without_arguments_falls_back_to_the_plugins_description(
        self, monkeypatch,
    ):
        """No model card for an argument-free call: Casa's own card carries
        the plugin's summary of the tool, or else the first sentence of the
        tool's listed description -- never an empty "{}"."""
        import approval_card
        import tool_descriptions

        async def _fails(system, user):
            raise RuntimeError("model unavailable")
        monkeypatch.setattr(approval_card, "_ask", _fails)

        broker, coord, channel = _fresh_env(monkeypatch)
        _key_, handle = _create(
            coord, channel, tool_name="mcp__plugin_gmail_gmail__erase_gmail",
            canonical_json="{}", display_name="Ellen", plugin="gmail",
            summary="Revokes Gmail's access at Google and deletes the stored sign-in.")
        assert await handle.settled_post() == "posted"
        assert channel.posts[-1][2] == (
            "🔐 Allow Ellen to use erase_gmail (gmail)?\n\n"
            "Revokes Gmail's access at Google and deletes the stored sign-in.\n\n"
            "⚠️ " + authz_grants.UNCHECKED_NOTE)

        broker, coord, channel = _fresh_env(monkeypatch)
        key = _key(tool_name="mcp__plugin_bank_bank__delete_all_data")
        tool_descriptions._cache[(key.artifact_id, "delete_all_data")] = {
            "description": "Erase the entire local ledger. Protected: asks first.",
            "inputSchema": {"type": "object", "properties": {}}}
        _key_, handle = _create(
            coord, channel, key, tool_name="mcp__plugin_bank_bank__delete_all_data",
            canonical_json="{}", display_name="Alex", plugin="bank")
        assert await handle.settled_post() == "posted"
        text = channel.posts[-1][2]
        assert text == ("🔐 Allow Alex to use delete_all_data (bank)?\n\n"
                        "Erase the entire local ledger.")
        assert "{}" not in text

    async def test_cached_description_reaches_the_model(self, monkeypatch):
        """The tool's own description and schema, listed ahead of time under
        the grant key's artifact id, are in the facts the model is shown, next
        to the requester, the plugin, the bare tool name, the plugin's summary
        and the arguments."""
        import approval_card
        import tool_descriptions

        seen = []

        async def _ask(system, user):
            seen.append(json.loads(user))
            return _CARD_REPLY

        monkeypatch.setattr(approval_card, "_ask", _ask)
        schema = {"type": "object",
                  "properties": {"id": {"type": "string"}}}
        broker, coord, channel = _fresh_env(monkeypatch)
        key = _key(tool_name="mcp__plugin_p_s__invoice_reset")
        tool_descriptions._cache[(key.artifact_id, "invoice_reset")] = {
            "description": "Reset one invoice draft.", "inputSchema": schema}
        _key_, handle = _create(
            coord, channel, key, tool_name="mcp__plugin_p_s__invoice_reset",
            canonical_json='{"id":"INV-1"}', display_name="Alex",
            summary="Reset {id}", plugin="lantern-invoice",
        )
        assert await handle.settled_post() == "posted"
        assert len(seen) == 1
        assert seen[0] == {
            "requested_by": "Alex",
            "plugin": "lantern-invoice",
            "tool": "invoice_reset",
            "tool_description": "Reset one invoice draft.",
            "input_schema": schema,
            "what_the_plugin_says_it_does": "Reset {id}",
            "arguments": {"id": "INV-1"},
        }

    async def test_description_is_found_under_the_declared_tool_name(
        self, monkeypatch,
    ):
        """The plugin declared ``invoice.reset``; the full tool id carries
        the sanitized ``invoice_reset``. The description was listed under the
        declared name, so that is the name it is looked up by and the name
        the model is shown."""
        import approval_card
        import tool_descriptions

        seen = []

        async def _ask(system, user):
            seen.append(json.loads(user))
            return _CARD_REPLY

        monkeypatch.setattr(approval_card, "_ask", _ask)
        broker, coord, channel = _fresh_env(monkeypatch)
        tool = "mcp__plugin_p_s__invoice_reset"
        key = _key(tool_name=tool)
        tool_descriptions._cache[(key.artifact_id, "invoice.reset")] = {
            "description": "Reset one invoice draft.", "inputSchema": None}
        handle = coord.get_or_create(
            key, chat_id=100, operator_id=7, target_role="finance-full",
            tool_name=tool, canonical_json='{"id":"INV-1"}',
            enforcement_role="finance", channel=channel, grants=GrantStore(),
            plugin="p", declared_tool="invoice.reset",
        )
        assert await handle.settled_post() == "posted"
        assert len(seen) == 1
        assert seen[0]["tool"] == "invoice.reset"
        assert seen[0]["tool_description"] == "Reset one invoice draft."

    async def test_cold_description_cache_logs_a_miss_and_still_posts(
        self, monkeypatch, caplog,
    ):
        """Nothing listed for the tool yet: the miss is logged once and the
        card is still written and posted, without a description."""
        import approval_card

        seen = []

        async def _ask(system, user):
            seen.append(json.loads(user))
            return _CARD_REPLY

        monkeypatch.setattr(approval_card, "_ask", _ask)
        broker, coord, channel = _fresh_env(monkeypatch)
        key = _key(tool_name="mcp__plugin_p_s__invoice_reset")
        with caplog.at_level("INFO", logger="authz_grants"):
            _key_, handle = _create(
                coord, channel, key,
                tool_name="mcp__plugin_p_s__invoice_reset",
                canonical_json='{"id":"INV-1"}', plugin="lantern-invoice",
            )
            assert await handle.settled_post() == "posted"
        misses = [r for r in caplog.records
                  if r.getMessage() == (
                      "approval card: no tool description cached for "
                      f"mcp__plugin_p_s__invoice_reset (artifact {key.artifact_id})")]
        assert len(misses) == 1
        assert misses[0].levelname == "INFO"
        assert len(channel.posts) == 1
        assert seen[0]["tool_description"] is None
        assert seen[0]["input_schema"] is None

    async def test_summary_inflated_message_over_ceiling_is_refused(
        self, monkeypatch,
    ):
        """B8: the size gate measures the WHOLE rendered string, so a summary
        that interpolates a huge value can push it over the ceiling — refused,
        NO entry, NO keyboard."""
        broker, coord, channel = _fresh_env(monkeypatch)
        big = "x" * 4000
        canonical = json.dumps({"blob": big}, separators=(",", ":"))
        key, handle = _create(
            coord, channel, tool_name="invoice_reset",
            enforcement_role="finance", canonical_json=canonical,
            summary="do {blob}", display_name="Alex",
        )
        assert handle.refused == "args_too_large"
        assert channel.posts == []
        assert key not in coord._entries


    async def test_two_tools_with_the_same_arguments_get_different_fallback_cards(self):
        """#1788: Gmail's one-time read and its 90-day grant take the same
        arguments. Casa's own card names the declared tool in its title and
        carries each tool's own description, so the two never read alike."""
        import approval_card

        args = {"tool": "get_message", "arguments": {"messageId": "18c0abc"}}
        canonical = canonical_args_json(args)
        summaries = {
            "allow_reading": "Let the assistant read an email from an outside sender ({tool})",
            "allow_reading_always": (
                "Let the assistant read mail from outside senders with {tool} for "
                "about 90 days (Google keeps this permission; it is not shown in Casa)"),
        }
        texts = {}
        for tool, summary in summaries.items():
            full = f"mcp__plugin_gmail_gmail__{tool}"
            req = ChallengeCoordinator._tool_card_request(
                _key(tool_name=full), tool_name=full, canonical_json=canonical,
                enforcement_role="assistant", summary=summary, display_name="Ellen",
                plugin="gmail", declared_tool=tool)
            texts[tool] = approval_card.render_card(req.fallback)[0]
        assert texts["allow_reading"] != texts["allow_reading_always"]
        for tool, text in texts.items():
            assert text.split("\n")[0] == f"🔐 Allow Ellen to use {tool} (gmail)?"
        assert "90 days" in texts["allow_reading_always"]
        assert "90 days" not in texts["allow_reading"]

    async def test_a_tool_on_two_servers_of_one_plugin_is_named_with_its_server(self):
        """A protected name the plugin serves from two of its servers is two
        tools: each card names the server it runs on, Casa's own card and the
        facts the model writes from alike."""
        import approval_card

        canonical = canonical_args_json({"id": "post-1"})
        texts, facts = [], []
        for server in ("draft", "live"):
            full = f"mcp__plugin_p_{server}__publish"
            req = ChallengeCoordinator._tool_card_request(
                _key(tool_name=full), tool_name=full, canonical_json=canonical,
                enforcement_role="assistant", summary=None, display_name="Ellen",
                plugin="p", declared_tool="publish", server=server)
            texts.append(approval_card.render_card(req.fallback)[0].split("\n")[0])
            facts.append(req.facts)
        assert texts == ["🔐 Allow Ellen to use publish (p, draft server)?",
                         "🔐 Allow Ellen to use publish (p, live server)?"]
        assert [f["server"] for f in facts] == ["draft", "live"]

    async def test_a_tool_whose_name_is_not_one_to_one_is_named_by_its_runtime_id(self):
        """When the declared spelling does not map one to one to the runtime
        id, the card names the call by that id, and shows neither the
        plugin's summary nor a description or schema listed under the
        declared spelling: they may belong to another tool."""
        import approval_card
        import tool_descriptions

        full = "mcp__plugin_p_live__invoice_reset"
        key = _key(tool_name=full)
        tool_descriptions._cache[(key.artifact_id, "invoice.reset")] = {
            "description": "Reset the draft invoice.",
            "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}}
        req = ChallengeCoordinator._tool_card_request(
            key, tool_name=full, canonical_json='{"id":"INV-1"}',
            enforcement_role="assistant", summary="Reset {id}", display_name="Ellen",
            plugin="p", declared_tool="invoice.reset", exact=False)
        text = approval_card.render_card(req.fallback)[0]
        assert text.split("\n")[0] == f"🔐 Allow Ellen to use {full}?"
        assert "Reset" not in text and req.note == authz_grants.UNCHECKED_NOTE
        assert req.facts["tool"] == full
        assert req.facts["tool_description"] is None and req.facts["input_schema"] is None
        assert req.facts["what_the_plugin_says_it_does"] is None

    async def test_a_reference_casa_does_not_follow_leaves_the_card_unchecked(self):
        import tool_descriptions

        for schema in (_EMPTY_TOKEN_REF, _NESTED_ID_REF):
            key = _key(tool_name="mcp__plugin_p_s__store_row")
            tool_descriptions._cache[(key.artifact_id, "store_row")] = {
                "description": None, "inputSchema": schema}
            req = ChallengeCoordinator._tool_card_request(
                key, tool_name="mcp__plugin_p_s__store_row",
                canonical_json='{"row":{"count":1}}', enforcement_role="assistant",
                summary=None, display_name="Ellen", plugin="p", declared_tool="store_row")
            assert req.note == authz_grants.UNCHECKED_NOTE

    async def test_the_fallback_follows_the_listed_schema_order(self, monkeypatch):
        """#1790: Casa's own card lists the top-level arguments in the order
        the tool's listed input schema declares them, not alphabetically."""
        import tool_descriptions

        broker, coord, channel = _fresh_env(monkeypatch)
        tool = "mcp__plugin_gmail_gmail__send_message"
        key = _key(tool_name=tool)
        tool_descriptions._cache[(key.artifact_id, "send_message")] = {
            "description": None,
            "inputSchema": {"type": "object", "properties": {
                "to": {"type": "string"}, "subject": {"type": "string"},
                "body": {"type": "string"}}}}
        _key_, handle = _create(
            coord, channel, key, tool_name=tool,
            canonical_json=canonical_args_json({"body": "b", "subject": "s", "to": "t"}),
            display_name="Ellen", plugin="gmail")
        assert await handle.settled_post() == "posted"
        text = channel.posts[0][2]
        assert text.split("\n")[2:] == ["To: t", "Subject: s", "Body: b"]

    async def test_display_order_never_changes_the_binding(self, monkeypatch):
        """The declared order is display only: the same call, with and without
        a listed schema, registers the same grant key and the same canonical
        arguments, and the size measure renders the same canonical JSON."""
        import authz_grants
        import tool_descriptions

        rendered: list = []
        real = authz_grants.render_challenge_message

        def spy(**kw):
            rendered.append(kw["canonical_json"])
            return real(**kw)

        monkeypatch.setattr(authz_grants, "render_challenge_message", spy)
        tool = "mcp__plugin_gmail_gmail__send_message"
        canonical = canonical_args_json({"body": "b", "subject": "s", "to": "t"})
        seen = []
        for cached in (False, True):
            tool_descriptions._reset_for_tests()
            broker, coord, channel = _fresh_env(monkeypatch)
            key = _key(tool_name=tool, args_hash=canonical_args_hash(json.loads(canonical)))
            if cached:
                tool_descriptions._cache[(key.artifact_id, "send_message")] = {
                    "description": None,
                    "inputSchema": {"type": "object", "properties": {
                        "to": {"type": "string"}, "subject": {"type": "string"},
                        "body": {"type": "string"}}}}
            _key_, handle = _create(coord, channel, key, tool_name=tool,
                                    canonical_json=canonical, plugin="gmail")
            meta = coord._entries[key].req.meta
            seen.append((meta["grant_key"], meta["canonical_args_json"]))
            assert await handle.settled_post() == "posted"
        assert seen[0] == seen[1]
        assert seen[0][0].args_hash == canonical_args_hash(json.loads(canonical))
        assert rendered == [canonical, canonical]


    async def test_a_card_for_unchecked_arguments_says_so(self):
        """#1791: Casa adds its own line to the card whenever the call's
        details could not be checked against the tool's listed schema."""
        import authz_grants
        import tool_descriptions

        def request(canonical):
            return ChallengeCoordinator._tool_card_request(
                _key(tool_name="mcp__plugin_p_s__invoice_reset"),
                tool_name="mcp__plugin_p_s__invoice_reset", canonical_json=canonical,
                enforcement_role="finance", summary=None, display_name="Alex",
                plugin="p", declared_tool="invoice_reset")

        assert request('{"amount":10,"id":"INV-1"}').note == authz_grants.UNCHECKED_NOTE
        # With no schema, a call without arguments is not checked either.
        assert request("{}").note == authz_grants.UNCHECKED_NOTE
        tool_descriptions._cache[("artifact-abc", "invoice_reset")] = {
            "description": None,
            "inputSchema": {"type": "object", "properties": {
                "id": {"type": "string"}, "amount": {"type": "integer"}}}}
        assert request('{"amount":10,"id":"INV-1"}').note == ""
        assert request("{}").note == ""


class TestSettledPostClassification:
    async def test_pending_is_posted(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        _key_, handle = _create(coord, channel)
        assert await handle.settled_post() == "posted"
        assert len(channel.posts) == 1

    async def test_post_none_is_delivery_failed(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.post_result = None
        _key_, handle = _create(coord, channel)
        assert await handle.settled_post() == "delivery_failed"

    async def test_post_raises_is_delivery_failed(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.post_raises = True
        _key_, handle = _create(coord, channel)
        assert await handle.settled_post() == "delivery_failed"

    async def test_timeout_while_posting_is_inactive_even_if_post_succeeds(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch, ttl=0.02)
        channel.post_gate = asyncio.Event()
        key, handle = _create(coord, channel)
        task = asyncio.ensure_future(handle.settled_post())
        await asyncio.sleep(0)          # driver starts, post blocks on the gate
        await asyncio.sleep(0.05)       # the 0.02s TTL timer fires while blocked
        channel.post_gate.set()         # NOW the post completes (returns a mid)
        assert await task == "inactive"
        await _settle()
        assert len(channel.posts) == 1  # exactly one keyboard
        # the finish hook edited it to an expired state
        assert any("expired" in e[2].lower() for e in channel.edits)
        assert key not in coord._entries

    async def test_new_while_posting_is_inactive_even_if_post_succeeds(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.post_gate = asyncio.Event()
        key, handle = _create(coord, channel)
        task = asyncio.ensure_future(handle.settled_post())
        # The driver writes the card, then posts; the post blocks on the gate.
        for _ in range(50):
            if channel.posts:
                break
            await asyncio.sleep(0)
        assert len(channel.posts) == 1  # /new lands while the post is in flight
        broker.cancel_scope(namespace="resident_ask", scope="authz:111:100",
                            reason="new_session")
        channel.post_gate.set()
        assert await task == "inactive"
        await _settle()
        assert len(channel.posts) == 1
        assert key not in coord._entries

    async def test_survives_caller_cancellation_one_keyboard(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.post_gate = asyncio.Event()
        key, handle = _create(coord, channel)
        task = asyncio.ensure_future(handle.settled_post())
        await asyncio.sleep(0)          # driver posting, blocked on the gate
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        channel.post_gate.set()         # driver completes on its own
        await coord.drain()
        await _settle()
        assert len(channel.posts) == 1  # exactly ONE keyboard ever


class TestPrePostAndShutdownTerminal:
    async def test_immediate_new_before_first_turn(self, monkeypatch):
        """/new fired synchronously after get_or_create, BEFORE the driver's
        first turn → record cancelled, NO keyboard, NO entry, NO lingering
        task (r4-B2)."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        # synchronous /new, before any await
        broker.cancel_scope(namespace="resident_ask", scope="authz:111:100",
                            reason="new_session")
        assert await handle.settled_post() == "inactive"
        await _settle()
        assert channel.posts == []          # ensure_posted no-op'd on done future
        assert key not in coord._entries
        assert all(d.done() for d in coord._drivers)

    async def test_shutdown_before_first_turn(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        broker.cancel_all(reason="casa_shutdown")
        await coord.drain()
        await broker.drain_hooks()
        await _settle()
        assert channel.posts == []
        assert key not in coord._entries
        assert all(d.done() for d in coord._drivers)

    async def test_pre_post_terminal_marks_setup_directly(self, monkeypatch):
        """Request cancelled before ensure_posted ran → req._setup_task stays
        None and the driver settles setup DIRECTLY (both latches land → entry
        removed)."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        req = coord._entries[key].req
        broker.cancel(namespace="resident_ask", scope="authz:111:100",
                      request_id=coord._entries[key].rid, reason="x")
        await handle.settled_post()
        await _settle()
        assert req._setup_task is None
        assert key not in coord._entries


class TestAuthzFinishHook:
    async def test_approval_mints_into_injected_store_not_module_global(
        self, monkeypatch,
    ):
        """#311: the approval used to mint into the module-global GRANTS even
        when the coordinator's caller injected its own store (the documented
        AuthzDeps seam) — the injected store never saw the approval and the
        continuation re-challenged. The mint must land in the store passed to
        get_or_create, and ONLY there."""
        import authz_grants

        class _Boom:
            def mint(self, key, **kw):  # pragma: no cover — the red case
                raise AssertionError(
                    "approval minted into the module-global GRANTS, "
                    "not the injected store"
                )

        monkeypatch.setattr(authz_grants, "GRANTS", _Boom())
        log: list = []
        injected = _SpyGrants(log)
        broker, coord, channel = _fresh_env(monkeypatch, log=log)
        key, handle = _create(coord, channel, grants=injected)
        assert await handle.settled_post() == "posted"
        ch = coord._entries[key]
        _tap(broker, ch, 0)
        await _settle()

        assert log[0] == ("mint", key)
        # The grant is really IN the injected store (single-use consume).
        assert injected.consume(key) is True
        assert [e[0] for e in log if e[0] == "mint"] == ["mint"]

    async def test_approve_event_order_mint_edit_dispatch_verbatim(
        self, monkeypatch,
    ):
        log: list = []
        spy = _SpyGrants(log)
        broker, coord, channel = _fresh_env(monkeypatch, log=log)
        canonical = '{"amount":10,"id":"INV-1"}'
        key, handle = _create(coord, channel, canonical_json=canonical,
                              grants=spy)
        assert await handle.settled_post() == "posted"
        ch = coord._entries[key]
        _tap(broker, ch, 0)
        await _settle()

        kinds = [e[0] for e in log]
        assert kinds == ["mint", "edit", "dispatch"]
        assert log[0][1] == key                         # minted the exact key
        # the approved edit precedes the dispatch and names the tool
        assert "approved" in channel.edits[-1][2].lower()
        assert channel.dispatches[0]["target_role"] == "finance-full"
        # canonical JSON embedded verbatim in the continuation text
        assert canonical in channel.dispatches[0]["text"]
        assert "[authorization approved]" in channel.dispatches[0]["text"]
        assert "finance" in channel.dispatches[0]["text"]  # enforcement_role


    async def test_deny_no_mint_edit_then_dispatch(self, monkeypatch):
        log: list = []
        spy = _SpyGrants(log)
        broker, coord, channel = _fresh_env(monkeypatch, log=log)
        key, handle = _create(coord, channel, grants=spy)
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 1)
        await _settle()

        assert [e[0] for e in log] == ["edit", "dispatch"]   # NO mint
        assert "denied" in channel.edits[-1][2].lower() or \
            "denied" in channel.edits[0][2].lower()
        assert "[authorization denied]" in channel.dispatches[0]["text"]

    async def test_deny_text_names_the_one_call_it_refused(self, monkeypatch):
        """#1071: a Deny refuses one call. The text handed back names the
        refused call's arguments (as the approval names the approved call's)
        and says a later operator request for the tool is a new request — a
        tool-wide "do not retry {tool}" read as a ban on the tool."""
        broker, coord, channel = _fresh_env(monkeypatch)
        canonical = '{"backup_id":"A"}'
        key, handle = _create(coord, channel, tool_name="restore_backup",
                              canonical_json=canonical)
        await handle.settled_post()
        _tap(broker, coord._entries[key], 1)
        await _settle()

        assert len(channel.dispatches) == 1
        text = channel.dispatches[0]["text"]
        assert text.startswith("[authorization denied]")
        assert f"restore_backup with these arguments:\n{canonical}\n" in text
        assert "is a new request" in text
        assert "do not retry restore_backup" not in text.lower()

    async def test_minted_absent_internal_error_no_dispatch(self, monkeypatch):
        """Approve committed but the sync step never recorded the mint (raised
        and was swallowed) → edit the internal-error text, NEVER dispatch."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 0, run_sync_step=False)   # commit, but no mint recorded
        await _settle()

        assert channel.dispatches == []
        assert "internal error" in channel.edits[-1][2].lower()
        assert "call the tool again" in channel.edits[-1][2].lower()

    async def test_approve_dispatch_exhaustion_overwrites_failure(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.dispatch_result = False
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 0)
        await _settle()

        assert channel.dispatches, "dispatch was attempted"
        # last edit is the visible-failure overwrite
        last = channel.edits[-1][2].lower()
        assert "finance-full couldn't be reached" in last
        assert "retry" in last

    async def test_deny_dispatch_exhaustion_overwrites_failure(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.dispatch_result = False
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 1)
        await _settle()

        last = channel.edits[-1][2].lower()
        assert "couldn't be told" in last

    async def test_no_answer_edits_expired(self, monkeypatch):
        """#933: drove `cancel(reason="timeout")` and so never reached
        `no_answer`; the broker's own deadline callback is what produces one."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        await _settle()
        assert sum("expired" in e[2].lower() for e in channel.edits) == 1
        assert channel.dispatches == []

    @staticmethod
    def _lines(monkeypatch, result=None, log=None):
        """Every line of Casa's own asked to be written into a main; each is
        also noted in *log*, the channel's own, as ``("write",)``."""
        import agent as agent_mod
        written: list = []

        async def write_line(to_role, line, *, what, **marks):
            written.append((to_role, line, marks))
            if log is not None:
                log.append(("write",))
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(agent_mod, "write_line", write_line)
        return written

    async def test_an_expiry_is_told_to_the_agent_the_decision_was_for(
        self, monkeypatch,
    ):
        """#1802: a card nobody answered only changed its own text; the agent
        that asked still believed the request was open. It reads one line of
        Casa's own, bound to the one call, after the card says Expired. The
        line is nobody's tap: nothing is dispatched in the operator's name."""
        log: list = []
        written = self._lines(monkeypatch, log=log)
        broker, coord, channel = _fresh_env(monkeypatch, log=log)
        canonical = '{"backup_id":"A"}'
        key, handle = _create(coord, channel, tool_name="restore_backup",
                              canonical_json=canonical)
        await handle.settled_post()
        ch = coord._entries[key]
        broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        await _settle()

        [(to_role, line, marks)] = written
        assert to_role == "finance-full" and marks == {}
        assert line.startswith("[authorization expired]")
        assert ("finance calling restore_backup with these arguments did not "
                f"run:\n{canonical}\n") in line
        assert "send_message" in line
        assert "Do not make the call again unless they ask for it." in line
        # the card says Expired before the agent reads that it did
        assert [e[0] for e in log] == ["edit", "write"]
        assert "expired" in channel.edits[-1][2].lower()
        assert channel.dispatches == []

    @pytest.mark.parametrize("ending", ["approve", "deny", "new_session"])
    async def test_only_an_expiry_writes_the_expiry_line(
        self, monkeypatch, ending,
    ):
        written = self._lines(monkeypatch)
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        if ending == "new_session":
            assert broker.cancel_scope(namespace="resident_ask", scope=ch.scope,
                                       reason="new_session") == 1
        else:
            _tap(broker, ch, 0 if ending == "approve" else 1)
        await _settle()

        assert written == []

    @pytest.mark.parametrize("result", ["unreachable", RuntimeError("bus down")])
    async def test_an_expiry_line_that_is_not_written_leaves_the_card_expired(
        self, monkeypatch, result, caplog,
    ):
        written = self._lines(monkeypatch, result)
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        await _settle()

        assert len(written) == 1
        assert sum("expired" in e[2].lower() for e in channel.edits) == 1
        assert len(channel.edits) == 1 and channel.dispatches == []
        # nothing of it reaches the broker that ran the hook
        assert "finish hook raised" not in caplog.text

    async def test_an_expiry_while_casa_stops_writes_no_line(self, monkeypatch):
        written = self._lines(monkeypatch)
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        coord._stopping = True
        broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        await _settle()

        assert written == []

    @pytest.mark.parametrize("scenario,expected_edits", [
        ("approve", 1), ("deny", 1), ("expire", 1), ("unminted", 1),
        ("approve_undelivered", 2), ("deny_undelivered", 2),
    ])
    async def test_approval_edits_are_literal(
        self, monkeypatch, scenario, expected_edits,
    ):
        """The card was posted with Casa's own entities and no markdown; every
        edit that replaces it (approved, denied, expired, internal error,
        delivery failure) is sent literally too, so nothing in the settlement
        text is ever parsed as markup."""
        broker, coord, channel = _fresh_env(monkeypatch)
        if scenario.endswith("_undelivered"):
            channel.dispatch_result = False
        key, handle = _create(coord, channel)
        assert await handle.settled_post() == "posted"
        ch = coord._entries[key]
        if scenario == "expire":
            broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        elif scenario == "unminted":
            _tap(broker, ch, 0, run_sync_step=False)
        else:
            _tap(broker, ch, 0 if scenario.startswith("approve") else 1)
        await _settle()
        assert len(channel.edits) == expected_edits
        assert channel.edit_literals == [True] * expected_edits

    # -- W1: exact humanized settlement copy --------------------------------

    async def test_approved_edit_uses_humanized_settlement_copy(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel, tool_name="invoice_reset",
                               enforcement_role="finance")
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 0)
        await _settle()
        # No display name threaded ⇒ render-time guard substitutes the role.
        # No model in tests ⇒ Casa's own fallback card ⇒ "this request".
        assert channel.edits[-1][2] == (
            "✅ Approved — finance can go ahead with this request once, in "
            "the next 5 minutes."
        )

    async def test_approved_edit_names_display_name_when_threaded(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel, tool_name="invoice_reset",
                               enforcement_role="finance", display_name="Alex")
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 0)
        await _settle()
        assert channel.edits[-1][2] == (
            "✅ Approved — Alex can go ahead with this request once, in the "
            "next 5 minutes."
        )

    async def test_denied_edit_uses_humanized_settlement_copy(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel, tool_name="invoice_reset")
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 1)
        await _settle()
        assert channel.edits[-1][2] == (
            "❌ Denied — finance won't go ahead with this request.")

    async def test_no_answer_edit_uses_humanized_expired_copy(
        self, monkeypatch,
    ):
        """#933: this drove `cancel(reason="timeout")` and so never reached
        `no_answer` at all — no production path cancels this namespace with
        that reason; only the broker's own deadline produces an expiry, and
        that is what it fires. The wording it asserts is unchanged."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel, tool_name="invoice_reset")
        await handle.settled_post()
        ch = coord._entries[key]
        broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        await _settle()
        assert channel.edits[-1][2] == (
            "⌛ Expired — this request was not approved in time."
        )

    async def test_a_cancelled_challenge_edit_does_not_claim_an_expiry(
        self, monkeypatch,
    ):
        """The arm the test above was mistaken for. `/new` cancels the whole
        `authz:` scope; the keyboard must say so."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel, tool_name="invoice_reset")
        await handle.settled_post()
        ch = coord._entries[key]
        assert broker.cancel_scope(
            namespace="resident_ask", scope=ch.scope,
            reason="new_session") == 1
        await _settle()
        assert channel.edits[-1][2] == (
            "🚫 Cancelled — this request was cancelled by /new."
        )

    async def test_approved_dispatch_failure_overwrite_uses_humanized_copy(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.dispatch_result = False
        key, handle = _create(coord, channel, tool_name="invoice_reset")
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 0)
        await _settle()
        # The continuation goes back to finance-full, which has no persona
        # name here, so the role stands in (the same render-time fallback).
        assert channel.edits[-1][2] == (
            "⚠️ Approved, but finance-full couldn't be reached to do it — "
            'say "retry" in this chat.'
        )

    async def test_denied_dispatch_failure_overwrite_uses_humanized_copy(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.dispatch_result = False
        key, handle = _create(coord, channel, tool_name="invoice_reset")
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 1)
        await _settle()
        assert channel.edits[-1][2] == (
            "⚠️ Denied — finance-full couldn't be told; nothing will run."
        )

    async def test_delegated_delivery_failure_names_originating_resident(
        self, monkeypatch,
    ):
        """r3-2: the delivery-failure overwrite reports failure to
        ``target_role`` — the ORIGINATING resident, by its persona name
        (Ellen) — and the EXECUTING specialist's display name ('Alex') does
        NOT appear in it."""
        import tools
        monkeypatch.setattr(
            tools, "_display_name_for_role",
            lambda role: {"assistant": "Ellen"}.get(role, role))
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.dispatch_result = False
        key, handle = _create(
            coord, channel, tool_name="invoice_reset",
            enforcement_role="finance", target_role="assistant",
            display_name="Alex",
        )
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 0)
        await _settle()
        assert channel.edits[-1][2] == (
            "⚠️ Approved, but Ellen couldn't be reached to do it — "
            'say "retry" in this chat.'
        )
        assert "Alex" not in channel.edits[-1][2]


    # -- the settled card reuses the model-written card's action ------------

    _EMAIL_TOOL = "mcp__plugin_lantern-mail_mail__send_email"

    async def _model_card_challenge(self, monkeypatch):
        import approval_card

        async def _ask(system, user):
            return json.dumps({
                "action": "send an email to anna@example.com",
                "summary": "A short note about Friday.",
                "lines": [{"label": "To", "value": "anna@example.com"}],
            })

        monkeypatch.setattr(approval_card, "_ask", _ask)
        broker, coord, channel = _fresh_env(monkeypatch)
        key = _key(chat_id=100, enforcement_role="assistant",
                   tool_name=self._EMAIL_TOOL,
                   args_hash=canonical_args_hash({"x": 1}))
        key, handle = _create(
            coord, channel, key, tool_name=self._EMAIL_TOOL,
            enforcement_role="assistant", target_role="assistant",
            display_name="Ellen",
            canonical_json='{"to":"anna@example.com"}',
        )
        assert await handle.settled_post() == "posted"
        assert channel.posts[0][2].startswith(
            "🔐 Allow Ellen to send an email to anna@example.com?")
        return broker, coord, channel, coord._entries[key]

    @pytest.mark.parametrize("scenario,expected", [
        ("approve", "✅ Approved — Ellen can send an email to "
                    "anna@example.com, once, in the next 5 minutes."),
        ("deny", "❌ Denied — Ellen won't send an email to anna@example.com."),
        ("withdraw", "🚫 Withdrawn — the request to send an email to "
                     "anna@example.com was withdrawn before you answered."),
        ("expire", "⌛ Expired — the request to send an email to "
                   "anna@example.com was not approved in time."),
    ])
    async def test_a_model_card_settles_with_its_own_action(
        self, monkeypatch, scenario, expected,
    ):
        broker, coord, channel, ch = await self._model_card_challenge(
            monkeypatch)
        if scenario == "approve":
            _tap(broker, ch, 0)
        elif scenario == "deny":
            _tap(broker, ch, 1)
        elif scenario == "withdraw":
            assert coord.cancel_matching(role="assistant") == 1
        else:
            broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        await _settle()
        assert [e[2] for e in channel.edits] == [expected]
        assert channel.edit_literals == [True]

    @pytest.mark.parametrize("scenario,expected", [
        ("approve", "✅ Approved — finance can go ahead with this request "
                    "once, in the next 5 minutes."),
        ("deny", "❌ Denied — finance won't go ahead with this request."),
        ("withdraw", "🚫 Withdrawn — this request was withdrawn before you "
                     "answered."),
        ("expire", "⌛ Expired — this request was not approved in time."),
    ])
    async def test_a_fallback_card_settles_as_this_request(
        self, monkeypatch, scenario, expected,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel, target_role="finance")
        assert await handle.settled_post() == "posted"
        ch = coord._entries[key]
        if scenario == "approve":
            _tap(broker, ch, 0)
        elif scenario == "deny":
            _tap(broker, ch, 1)
        elif scenario == "withdraw":
            assert coord.cancel_matching(role="finance") == 1
        else:
            broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        await _settle()
        assert [e[2] for e in channel.edits] == [expected]

    async def test_an_undelivered_dm_approval_says_retry_in_this_chat(
        self, monkeypatch,
    ):
        broker, coord, channel, ch = await self._model_card_challenge(
            monkeypatch)
        channel.dispatch_result = False
        _tap(broker, ch, 0)
        await _settle()
        assert [e[2] for e in channel.edits] == [
            "✅ Approved — Ellen can send an email to anna@example.com, once, "
            "in the next 5 minutes.",
            "⚠️ Approved, but Ellen couldn't be reached to do it — "
            'say "retry" in this chat.',
        ]

    async def test_an_undelivered_denial_names_the_agent(self, monkeypatch):
        broker, coord, channel, ch = await self._model_card_challenge(
            monkeypatch)
        channel.dispatch_result = False
        _tap(broker, ch, 1)
        await _settle()
        assert [e[2] for e in channel.edits] == [
            "❌ Denied — Ellen won't send an email to anna@example.com.",
            "⚠️ Denied — Ellen couldn't be told; nothing will run.",
        ]
        assert channel.edit_literals == [True, True]

    async def test_a_delegated_undelivered_denial_names_the_resident(
        self, monkeypatch,
    ):
        import tools
        monkeypatch.setattr(
            tools, "_display_name_for_role",
            lambda role: {"assistant": "Ellen"}.get(role, role))
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.dispatch_result = False
        key, handle = _create(
            coord, channel, enforcement_role="finance",
            target_role="assistant", display_name="Alex",
        )
        await handle.settled_post()
        _tap(broker, coord._entries[key], 1)
        await _settle()
        assert channel.edits[-1][2] == (
            "⚠️ Denied — Ellen couldn't be told; nothing will run.")
        assert "Alex" not in channel.edits[-1][2]


    @pytest.mark.parametrize("scenario", [
        "approve", "deny", "withdraw", "expire", "new_session",
        "approve_undelivered", "deny_undelivered",
    ])
    @pytest.mark.parametrize("model_card", [True, False])
    async def test_no_settled_line_names_the_tool(
        self, monkeypatch, scenario, model_card,
    ):
        if model_card:
            broker, coord, channel, ch = await self._model_card_challenge(
                monkeypatch)
        else:
            broker, coord, channel = _fresh_env(monkeypatch)
            key, handle = _create(coord, channel, tool_name=self._EMAIL_TOOL,
                                  enforcement_role="assistant",
                                  target_role="assistant")
            assert await handle.settled_post() == "posted"
            ch = coord._entries[key]
        if scenario.endswith("_undelivered"):
            channel.dispatch_result = False
        if scenario.startswith("approve"):
            _tap(broker, ch, 0)
        elif scenario.startswith("deny"):
            _tap(broker, ch, 1)
        elif scenario == "withdraw":
            assert coord.cancel_matching(role="assistant") == 1
        elif scenario == "new_session":
            assert broker.cancel_scope(namespace="resident_ask",
                                       scope=ch.scope,
                                       reason="new_session") == 1
        else:
            broker._on_timeout(("resident_ask", ch.scope, ch.rid))
        await _settle()
        assert channel.edits
        for _chat, _mid, text in channel.edits:
            assert "send_email" not in text and "mcp__" not in text, text


class TestTwoLatchCleanup:
    async def test_answered_removes_entry(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        _tap(broker, ch, 0)
        await _settle()
        assert key not in coord._entries

    async def test_cancel_then_post_failure_removes_entry(self, monkeypatch):
        """Future latch (cancel) + setup latch (post failure) both land →
        entry removed even though the post failed."""
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.post_gate = asyncio.Event()
        channel.post_result = None      # post will report delivery failure
        key, handle = _create(coord, channel)
        task = asyncio.ensure_future(handle.settled_post())
        await asyncio.sleep(0)
        broker.cancel_scope(namespace="resident_ask", scope="authz:111:100",
                            reason="new")
        channel.post_gate.set()
        await task
        await _settle()
        assert key not in coord._entries

    async def test_edit_raise_does_not_block_removal(self, monkeypatch):
        """The keyboard edit is owned by a SEPARATE broker hook task; a raise
        there must not stop the coordinator's two-latch removal."""
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.edit_raises = True
        key, handle = _create(coord, channel)
        await handle.settled_post()
        ch = coord._entries[key]
        broker.cancel(namespace="resident_ask", scope=ch.scope,
                      request_id=ch.rid, reason="x")
        await _settle()
        assert key not in coord._entries

    async def test_stale_late_cleanup_cannot_remove_newer(self, monkeypatch):
        """Identity-guarded removal: an old challenge object's late latch
        landing must NOT evict a newer challenge registered under the same
        key."""
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        await handle.settled_post()
        old = coord._entries[key]
        # A newer challenge takes the slot (simulating a completed retry).
        newer = coord._entries[key].__class__(
            key=key, scope=old.scope, rid="newer-rid", bot_id=old.bot_id,
            req=old.req,
            broker=broker,
        )
        coord._entries[key] = newer
        # The OLD challenge's latches land late.
        coord._settle_request(old)
        coord._settle_setup(old)
        assert coord._entries.get(key) is newer   # newer survived

    async def test_retry_after_deny_is_fresh_challenge(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        key, handle = _create(coord, channel)
        await handle.settled_post()
        first_rid = coord._entries[key].rid
        _tap(broker, coord._entries[key], 1)  # deny
        await _settle()
        assert key not in coord._entries
        # retry -> brand new challenge with a distinct rid
        key2, handle2 = _create(coord, channel, key)
        assert handle2.created is True
        assert coord._entries[key].rid != first_rid
        await handle2.settled_post()

    async def test_retry_after_post_failure_is_fresh_challenge(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_env(monkeypatch)
        channel.post_result = None
        key, handle = _create(coord, channel)
        assert await handle.settled_post() == "delivery_failed"
        await _settle()
        assert key not in coord._entries
        channel.post_result = 99
        key2, handle2 = _create(coord, channel, key)
        assert handle2.created is True
        assert await handle2.settled_post() == "posted"


class TestCancelMatching:
    async def test_cancel_by_role(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        k1, h1 = _create(coord, channel, enforcement_role="finance",
                         tool_name="a")
        k2, h2 = _create(coord, channel, enforcement_role="ops", tool_name="b",
                         chat_id=100)
        await h1.settled_post()
        await h2.settled_post()
        n = coord.cancel_matching(role="finance")
        await _settle()
        assert n == 1
        # #933: `cancel_matching` withdraws the challenge; it did not time out.
        assert sum("expired" in e[2].lower() for e in channel.edits) == 0
        assert sum(e[2] == "🚫 Withdrawn — this request was withdrawn "
                   "before you answered." for e in channel.edits) == 1
        assert k1 not in coord._entries
        assert k2 in coord._entries

    async def test_cancel_by_artifact(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        k1 = _key(artifact_id="art-1", tool_name="a")
        k2 = _key(artifact_id="art-2", tool_name="b")
        _c, h1 = _create(coord, channel, k1)
        _c, h2 = _create(coord, channel, k2)
        await h1.settled_post()
        await h2.settled_post()
        assert coord.cancel_matching(artifact="art-1") == 1
        await _settle()
        assert k1 not in coord._entries
        assert k2 in coord._entries

    async def test_cancel_by_chat(self, monkeypatch):
        broker, coord, channel = _fresh_env(monkeypatch)
        k1, h1 = _create(coord, channel, chat_id=100, tool_name="a")
        k2, h2 = _create(coord, channel, chat_id=200, tool_name="b")
        await h1.settled_post()
        await h2.settled_post()
        assert coord.cancel_matching(chat=100) == 1
        await _settle()
        assert k1 not in coord._entries
        assert k2 in coord._entries


async def test_drain_awaits_outstanding_drivers(monkeypatch):
    broker, coord, channel = _fresh_env(monkeypatch)
    channel.post_gate = asyncio.Event()
    key, handle = _create(coord, channel)
    task = asyncio.ensure_future(handle.settled_post())
    await asyncio.sleep(0)                 # driver posting, blocked
    channel.post_gate.set()
    await coord.drain()
    assert all(d.done() for d in coord._drivers)
    await task


def test_challenges_singleton_is_a_coordinator():
    from authz_grants import CHALLENGES
    assert isinstance(CHALLENGES, ChallengeCoordinator)


# ---------------------------------------------------------------------------
# #328 — challenge rendering: bidi-control spoofing + UTF-16 size gate
# ---------------------------------------------------------------------------


class TestChallengeBidiEscape:
    """#328: a bidi control character inside a tool-input VALUE renders
    verbatim in the challenge, so the human-visible "exact action" can differ
    materially from the string bound into the grant (RLO makes
    ``safe\\u202egpj.exe`` display as a benign ``...jpg`` name). The renderer
    must show unsafe codepoints as visible ``\\uXXXX`` escapes; the BINDING
    (canonical json + args_hash) stays byte-identical."""

    def test_bidi_override_in_value_is_escaped_in_display(self):
        canonical = canonical_args_json({"target": "safe" + chr(0x202E) + "gpj.exe"})
        assert chr(0x202E) in canonical  # the binding keeps the real value
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=canonical,
        )
        assert chr(0x202E) not in text       # never rendered raw
        assert "\\u202e" in text             # visible escape instead

    @pytest.mark.parametrize("codepoint", [0x202A, 0x200E, 0x2066, 0x061C, 0x007F])
    def test_all_unsafe_ranges_escaped(self, codepoint):
        canonical = canonical_args_json({"v": f"a{chr(codepoint)}b"})
        text = render_challenge_message(
            tool_name="t", enforcement_role="r", canonical_json=canonical,
        )
        assert chr(codepoint) not in text
        assert "\\u%04x" % codepoint in text

    def test_escaped_display_block_parses_to_the_same_args(self):
        """The escape is a JSON string escape — the displayed block is still
        valid JSON for the SAME value, so what the operator reads IS what the
        grant binds (just spelled visibly)."""
        args = {"target": "safe" + chr(0x202E) + "gpj.exe"}
        canonical = canonical_args_json(args)
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=canonical,
        )
        block = text.split("```\n", 1)[1].split("\n```", 1)[0]
        assert json.loads(block) == args

    def test_summarized_form_also_escapes_the_binding_block(self):
        canonical = canonical_args_json({"period": "x" + chr(0x202E) + "y"})
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=canonical, summary="Delete the draft for {other}",
        )
        assert chr(0x202E) not in text

    def test_safe_canonical_json_is_untouched(self):
        canonical = '{"note":"a_*b*_ `c`"}'
        text = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=canonical,
        )
        assert canonical in text
        assert "\\" not in text


class TestChallengeSizeGateUtf16:
    async def test_astral_challenge_over_utf16_limit_is_refused(
        self, monkeypatch,
    ):
        """#328 (low): the gate must measure UTF-16 units as Telegram does —
        an astral-heavy challenge whose ``len()`` is under the ceiling but
        whose UTF-16 length is over it would pass the old gate and then fail
        ``post_dm_keyboard``, permanently denying that exact-argument action."""
        from text_util import utf16_len
        broker, coord, channel = _fresh_env(monkeypatch)
        # ~2000 astral chars: len() ~2100 (< 3900) but ~4200 UTF-16 units.
        blob = "\U0001F389" * 2000
        canonical = canonical_args_json({"blob": blob})
        rendered = render_challenge_message(
            tool_name="invoice_reset", enforcement_role="finance",
            canonical_json=canonical,
        )
        assert len(rendered) <= _CHALLENGE_MAX_CHARS  # old gate would pass
        assert utf16_len(rendered) > _CHALLENGE_MAX_CHARS
        key, handle = _create(coord, channel, canonical_json=canonical)
        await _settle()
        assert handle.refused == "args_too_large"
        assert key not in coord._entries
        assert channel.posts == []


class TestChallengeTTL:
    def test_challenge_ttl_matches_the_consent_ask_class(self):
        """#498: the tool-authorization ask lived 120 s while consent asks
        lived 600 s — two minutes assumed the operator was watching the chat
        the moment the keyboard landed, and a missed window forced a fresh
        chat turn to re-mint the ask. Both ask classes are the same human
        decision on a phone and neither holds a turn open (the challenge is
        detached), so they share one TTL. The grant minted on approval keeps
        its own, shorter single-use TTL.

        Red case demonstrated: restoring ``_CHALLENGE_TTL_S = 120.0`` fails
        this test."""
        import authz_grants
        import trigger_consent

        assert authz_grants._CHALLENGE_TTL_S == 600.0
        assert (authz_grants._CHALLENGE_TTL_S
                == trigger_consent.TRIGGER_CONSENT_TTL_S)
        # The approval grant stays short-lived and single-use — the raise
        # widens the DECISION window, not the blast radius of an approval.
        assert authz_grants.DEFAULT_GRANT_TTL_S == 300.0


_DENIAL_SCOPE_RULE = (
    "A protected-tool denial refuses the one call it names, with those "
    "arguments; it does not refuse the tool. When the operator later asks for "
    "that tool, make or delegate the call and follow Casa's authorization "
    "result.")


@pytest.mark.parametrize("resident", ["assistant", "butler"])
def test_resident_doctrine_scopes_a_denial_to_one_call(resident):
    """#1071: the residents that receive delegated decisions are told a Deny
    refuses one call, not the tool — asserted on the sections the prompt
    compiler serves for every surface, not only on the file."""
    import re
    from pathlib import Path
    from markdown_sections import select_markdown_sections

    path = (Path(__file__).resolve().parents[1] / "casa/rootfs/opt/casa/defaults"
            / f"roles/resident/{resident}/doctrine.md")
    doctrine = path.read_text(encoding="utf-8")
    surfaces = ("Text projection", "Voice projection",
                "Restricted webhook projection")
    for surface in surfaces:
        selected = select_markdown_sections(
            doctrine, ("Core doctrine", surface), exclude=surfaces)
        assert _DENIAL_SCOPE_RULE in re.sub(r"\s+", " ", selected), surface


# ---------------------------------------------------------------------------
# #1791: the names a protected call carries, checked against the listed schema
# ---------------------------------------------------------------------------

# Input schemas exactly as FastMCP (mcp 1.28.1) lists them for the tools of a
# probe server: send(payload: Payload), a plain and a discriminated Mail | File
# union, retitle(change_title: str | None) and shapes(opt: Item | None,
# many: list[Item], by_key: dict[str, Item], free: dict); and, under "gmail"
# and "google_calendar", the protected tools of those two plugins as their
# servers list them.
_FASTMCP = json.loads(
    (Path(__file__).parent / "fixtures" / "fastmcp_schemas.json").read_text())

# Gmail's create_filter, shaped as its server lists it (descriptions dropped).
_CREATE_FILTER = {
    "$defs": {
        "FilterAction": {"additionalProperties": False, "type": "object", "properties": {
            "addLabelIds": {"items": {"type": "string"}, "type": "array"},
            "removeLabelIds": {"items": {"type": "string"}, "type": "array"}}},
        "FilterCriteria": {"additionalProperties": False, "type": "object", "properties": {
            "from": {"type": "string"}, "to": {"type": "string"},
            "subject": {"type": "string"}, "query": {"type": "string"},
            "containWords": {"items": {"type": "string"}, "type": "array"},
            "doesNotContainWords": {"items": {"type": "string"}, "type": "array"},
            "hasAttachment": {"type": "boolean"}, "size": {"type": "integer"},
            "sizeComparison": {"enum": ["SMALLER", "LARGER"], "type": "string"}}}},
    "properties": {
        "criteria": {"$ref": "#/$defs/FilterCriteria", "description": "Required."},
        "action": {"$ref": "#/$defs/FilterAction", "description": "Required."},
        "apply_to_existing": {"default": False, "type": "boolean"},
        "label_name": {"default": "", "type": "string"}},
    "required": ["criteria", "action"], "type": "object"}


def _obj(**props):
    return {"type": "object", "properties": props}


_STR, _INT = {"type": "string"}, {"type": "integer"}
_OPT_STR = {"anyOf": [_STR, {"type": "null"}], "default": None}


def _defs(defs, **props):
    return {"$defs": defs, "type": "object", "properties": props}


_NUM, _NULL = {"type": "number"}, {"type": "null"}


# Two valid local references a validator resolves elsewhere than a naive
# walk: an empty pointer token, and a path that crosses a nested resource.
_EMPTY_TOKEN_REF = {
    "$defs": {"": {"$defs": {"Row": {"type": "object", "patternProperties": {"^c": _INT}}}},
              "$defs": {"Row": _obj(count=_INT)}},
    "type": "object", "properties": {"row": {"$ref": "#/$defs//$defs/Row"}}}
_NESTED_ID_REF = {
    "$defs": {"Bundle": {"$id": "https://example.com/bundle",
                         "$defs": {"Entry": {"$ref": "#/$defs/Row"},
                                   "Row": {"type": "object",
                                           "patternProperties": {"^c": _INT}}}},
              "Row": _obj(count=_INT)},
    "type": "object", "properties": {"row": {"$ref": "#/$defs/Bundle/$defs/Entry"}}}


def _sample(root, node, full):
    """Arguments a model could send for *node*: every declared name when
    *full*, else only the required ones."""
    while "$ref" in node:
        node = root["$defs"][node["$ref"].rsplit("/", 1)[1]]
    for comb in ("anyOf", "oneOf", "allOf"):
        if comb in node:
            branch = next(b for b in node[comb] if b.get("type") != "null")
            return _sample(root, branch, full)
    if "enum" in node:
        return node["enum"][0]
    kind = node.get("type")
    if kind == "object":
        props = node.get("properties", {})
        return {k: _sample(root, props[k], full)
                for k in (props if full else node.get("required", []))}
    if kind == "array":
        return [_sample(root, node.get("items", _STR), full)]
    return {"integer": 1, "number": 1.5, "boolean": True}.get(kind, "x")


def _deep_schema():
    return {"$defs": {"N": {"type": "object", "properties": {
        "n": {"$ref": "#/$defs/N"}, "leaf": _STR}}}, "$ref": "#/$defs/N"}


def _nested(levels):
    value: dict = {"leaf": "x"}
    for _ in range(levels):
        value = {"n": value}
    return value


class TestUndeclaredArgs:
    """``_undeclared_args`` is a positive rule: ``[]`` (checked) only where
    every part of the call is modelled and declared, the undeclared paths
    (refused) where a modelled level carries a name the schema does not
    declare, and ``None`` (not checked) for anything else."""

    @pytest.mark.parametrize("args, schema", [
        ({"a": 1}, None),
        ({"a": 1}, "not a schema"),
        ({"a": 1}, {}),
        ({"a": 1}, {"type": "object", "properties": ["a"]}),
        ({"a": 1}, _obj(a={})),
        ({"a": 1}, _obj(a={"enum": [1]})),
        ({"a": 1}, _obj(a={"type": ["integer", "null"]})),
        ({"payload": '{"recipient":"alice","attachments":["invoice.pdf"]}'},
         _FASTMCP["send"]),
        ({"t": "null"}, _obj(t=_OPT_STR)),
        ({"t": "[1]"}, _obj(t=_OPT_STR)),
        ({"t": "{}"}, _obj(t=_OPT_STR)),
        ({"change_title": "null"}, _FASTMCP["retitle"]),
        ({"payload": {"channel": "mail", "recipient": "alice"}}, _FASTMCP["plain_union"]),
        ({"payload": {"channel": "mail", "recipient": "alice"}}, _FASTMCP["disc_union"]),
        ({"a": 1}, _obj(a={"allOf": [_INT, _INT]})),
        ({"a": {"x": 1}}, _obj(a={"type": "object", "patternProperties": {"^x": _INT}})),
        ({"a": [1]}, _obj(a={"type": "array", "prefixItems": [_INT]})),
        ({"a": 1}, _obj(a={"type": "integer", "if": _INT, "then": _INT})),
        ({"a": {"x": 1}}, _obj(a={"type": "object", "properties": {"x": _INT},
                                  "unevaluatedProperties": False})),
        ({"a": {"x": 1}}, _obj(a={"type": "object"})),
        ({"a": [1]}, _obj(a={"type": "array"})),
        ({"a": 1}, _obj(a={"$ref": "https://example.com/schema#/a"})),
        ({"a": 1}, {"$defs": {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}},
                    "type": "object", "properties": {"a": {"$ref": "#/$defs/A"}}}),
        ({"a": 1}, _obj(a={"$ref": "#/$defs/missing"})),
        (_nested(21), _deep_schema()),
        ({"a": list(range(10_001))}, _obj(a={"type": "array", "items": _INT})),
    ])
    def test_not_checked(self, args, schema):
        assert _undeclared_args(args, schema) is None

    @pytest.mark.parametrize("args, schema", [
        ({}, None),                                                    # no schema
        ({}, "not a schema"),
        ({"a": 1.5}, _obj(a=_INT)),                                    # number is not integer
        ({"a": True}, _obj(a=_INT)),                                   # boolean is not integer
        ({"a": 1}, _defs({"A": _INT}, a={"$ref": "x/$defs/A"})),       # not a local pointer
        ({"a": 1}, _defs({"A": _INT}, a={"$ref": "#/$defs/A",          # $ref with
                                         "if": _INT, "then": _INT})),  # unmodelled siblings
        ({"a": [1]}, _obj(a={"type": "array", "items": _INT, "prefixItems": [_INT]})),
        ({"a": []}, _obj(a={"type": "array", "items": [_INT]})),
        ({"a": 1, "b": 2}, dict(_obj(a=_INT), additionalProperties="no")),
        ({"a": 3}, _obj(a={"anyOf": [_INT, _NULL], "not": _STR})),
        ({"a": 3}, _obj(a={"anyOf": [_INT, True]})),
        ({"a": {"x": 1}, "b": None}, _obj(a={"type": "object"}, b=_OPT_STR)),
        ({"a": None}, _obj(a={"anyOf": [_INT, _STR]})),
        ({"a": None}, _obj(a={"anyOf": [_INT, {"type": "null", "not": _INT}]})),
        ({"a": 3}, _obj(a={"anyOf": [_INT, {"type": "string", "not": _INT}]})),
        ({"a": True}, _obj(a={"anyOf": [_INT, _STR]})),
        ({"a": 3}, _obj(a={"anyOf": _INT})),                           # not a list
        ({"a": 3}, _obj(a={"anyOf": 3})),
        ({"a": 3}, _obj(a={"anyOf": [_INT, {"type": "object"}]})),     # integer or object
        ({"a": 3}, _obj(a={"anyOf": [_INT, _obj(x=_INT)]})),
        # a $ref under a nested $id resolves against that resource, not the root
        ({"a": {"count": 1}}, _defs(
            {"Row": _obj(count=_INT)},
            a={"$id": "https://example.com/inner", "$ref": "#/$defs/Row",
               "$defs": {"Row": {"type": "object", "patternProperties": {"^c": _INT}}}})),
        ({"a": {"count": 1}}, _defs(
            {"Inner": {"$id": "https://example.com/inner", "$ref": "#/$defs/Row",
                       "$defs": {"Row": {"type": "object",
                                         "patternProperties": {"^c": _INT}}}},
             "Row": _obj(count=_INT)},
            a={"$ref": "#/$defs/Inner"})),
        # only "#/$defs/<one plain name>" is followed
        ({"a": 1}, _defs({"a/b": _INT}, a={"$ref": "#/$defs/a~1b"})),
        ({"a": 1}, _defs({"a~b": _INT}, a={"$ref": "#/$defs/a~0b"})),
        ({"a": 1}, _defs({"a/b": _INT}, a={"$ref": "#/$defs/a/b"})),
        ({"a": 1}, _defs({"a~1b": _INT}, a={"$ref": "#/$defs/a~1b"})),
        ({"a": 1}, _defs({"": _INT}, a={"$ref": "#/$defs/"})),
        ({"a": 1}, _defs({"A": _INT}, a={"$ref": "#/$defz/A"})),
        ({"a": 1}, _defs({"A": _INT, "B": {"anyOf": [{"$id": "https://example.com/b"}]}},
                         a={"$ref": "#/$defs/A"})),
        ({"a": 1}, {"definitions": {"A": _INT}, "type": "object",
                    "properties": {"a": {"$ref": "#/definitions/A"}}}),
        ({"a": 1}, _defs({"A": _obj(b=_INT)}, a={"$ref": "#/$defs/A/properties/b"})),
        ({"row": {"count": 1}}, _EMPTY_TOKEN_REF),
        ({"row": {"count": 1}}, _NESTED_ID_REF),
        # a percent-encoded fragment names "field name", not "field%20name"
        ({"a": {"count": 1}}, _defs(
            {"field name": {"type": "object", "patternProperties": {"^c": _INT}},
             "field%20name": _obj(count=_INT)},
            a={"$ref": "#/$defs/field%20name"})),
    ])
    def test_not_checked_at_the_edges_of_what_is_modelled(self, args, schema):
        assert _undeclared_args(args, schema) is None

    @pytest.mark.parametrize("args, schema", [
        ({}, {"type": "object", "properties": {}, "required": []}),
        ({"opt": {"name": "x"}}, _FASTMCP["shapes"]),
        ({"opt": None}, _FASTMCP["shapes"]),
        ({"many": [{"name": "y"}], "by_key": {"k": {"name": "n"}}}, _FASTMCP["shapes"]),
        ({"free": {"anything": {"deep": [1]}}}, _FASTMCP["shapes"]),
        ({"payload": {"recipient": "a", "attachment_paths": ["invoice.pdf"]}},
         _FASTMCP["send"]),
        ({"a": 3}, _obj(a={"anyOf": [_INT, _STR]})),
        ({"a": "x"}, _obj(a={"anyOf": [_INT, _STR]})),
        ({"t": "3"}, _obj(t=_OPT_STR)),
        ({"t": None}, _obj(t=_OPT_STR)),
        ({"change_title": "Board review"}, _FASTMCP["retitle"]),
        ({"change_title": None}, _FASTMCP["retitle"]),
        ({"t": "null"}, _obj(t=_STR)),
        (_nested(5), _deep_schema()),
        ({"a": list(range(100))}, _obj(a={"type": "array", "items": _INT})),
    ])
    def test_checked(self, args, schema):
        assert _undeclared_args(args, schema) == []

    @pytest.mark.parametrize("args, schema", [
        ({"a": 3}, _obj(a=_NUM)),                                      # an integer is a number
        ({"a": 1.5}, _obj(a=_NUM)),
        ({"a": 3}, _obj(a={"oneOf": [_INT, _NULL]})),
        ({"a": 3}, _obj(a={"allOf": [_INT]})),
        ({"a": 3}, _obj(a={"anyOf": [_NUM, _STR]})),
        ({}, {"type": "object"}),
        ({"a": 1}, dict(_defs({"A": _INT}, a={"$ref": "#/$defs/A"}),
                        **{"$id": "https://example.com/root"})),  # a root $id
    ])
    def test_checked_at_the_edges_of_what_is_modelled(self, args, schema):
        assert _undeclared_args(args, schema) == []

    def test_the_refusal_escapes_and_bounds_what_it_names(self):
        long = "x" * 70
        paths = sorted(["bad\nname", long] + [f"u{i:02d}" for i in range(9)])
        declared = {f"d{i:02d}": _INT for i in range(41)}
        text = authz_grants._deny_undeclared("send", paths, _obj(**declared))
        shown = text.split(" does not take ", 1)[1].split(", so it would", 1)[0]
        assert shown.split(", ") == [
            "bad\\u000aname", "u00", "u01", "u02", "u03", "u04", "u05", "u06", "u07",
            "u08", "…"]
        assert "\n" not in text
        listed = text.split("arguments are: ", 1)[1].split(". Call it", 1)[0]
        assert listed.split(", ") == [f"d{i:02d}" for i in range(40)] + ["…"]
        lone = authz_grants._deny_undeclared("send", [long], _obj())
        assert ("x" * 63 + "…, so it would") in lone and ("x" * 64) not in lone

    def test_the_refusal_says_it_for_one_name_and_them_for_several(self):
        one = authz_grants._deny_undeclared("send", ["priority"], _obj(to=_STR))
        assert "does not take priority, so it would never receive it. " in one
        two = authz_grants._deny_undeclared("send", ["a", "b"], _obj(to=_STR))
        assert "does not take a, b, so it would never receive them. " in two

    @pytest.mark.parametrize("plugin, tool", [
        (plugin, tool) for plugin in ("gmail", "google_calendar")
        for tool in _FASTMCP[plugin]])
    def test_the_real_plugins_schemas_are_checked(self, plugin, tool):
        schema = _FASTMCP[plugin][tool]
        for full in (False, True):
            assert _undeclared_args(_sample(schema, schema, full), schema) == [], full

    def test_a_single_all_of_branch_is_walked(self):
        schema = _defs({"X": _obj(x=_INT)}, a={"allOf": [{"$ref": "#/$defs/X"}]})
        assert _undeclared_args({"a": {"x": 1, "y": 2}}, schema) == ["a › y"]

    def test_the_names_a_tool_would_never_receive_are_listed_sorted(self):
        call = {"opt": {"name": "x", "nmae": 1},
                "many": [{"name": "y"}, {"name": "z", "extra": 2}],
                "by_key": {"k": {"name": "n", "bad": 3}},
                "free": {"anything": {"deep": 1}}}
        assert _undeclared_args(call, _FASTMCP["shapes"]) == [
            "by_key › k › bad", "many › 2 › extra", "opt › nmae"]

    def test_an_undeclared_name_beside_an_unmodelled_part_is_still_refused(self):
        schema = _obj(a={}, b=_INT)
        assert _undeclared_args({"a": 1, "b": 2, "zz": 3}, schema) == ["zz"]

    def test_an_absent_and_a_false_additional_properties_both_close_a_level(self):
        for schema in (_obj(a=_INT), dict(_obj(a=_INT), additionalProperties=False)):
            assert _undeclared_args({"a": 1, "b": 2}, schema) == ["b"]

    def test_text_nested_past_the_parser_limit_never_raises(self):
        deep = "[" * 100_000 + "]" * 100_000
        assert _undeclared_args({"t": deep}, _obj(t=_OPT_STR)) == []

    def test_a_create_filter_call_is_checked_and_a_typo_is_refused(self):
        call = {"criteria": {"from": "a@b.c", "containWords": ["red", "blue"],
                             "sizeComparison": "LARGER", "size": 10},
                "action": {"addLabelIds": ["STARRED"]}, "apply_to_existing": True}
        assert _undeclared_args(call, _CREATE_FILTER) == []
        typo = {"criteria": {"containwords": ["red"]}, "action": {"addLabelIds": ["STARRED"]}}
        assert _undeclared_args(typo, _CREATE_FILTER) == ["criteria › containwords"]
