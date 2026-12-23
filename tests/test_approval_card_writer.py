"""The isolated model call that writes an approval card: budget, concurrency,
cache, bounded input and a fallback that never fails. The SDK is never
reached: every test replaces ``approval_card._ask``."""

import asyncio
import json
import time
from dataclasses import replace

import pytest

import approval_card
from approval_card import (
    Card, CardRequest, CardLine, card_from_reply, clear_cache, render_card, write_card,
)
from text_util import utf16_len

VALID_REPLY = json.dumps({
    "action": "send an email to Marco",
    "summary": "Sends the invoice for March.",
    "lines": [{"label": "To", "value": "marco@example.com", "sensitive": False}],
})
FALLBACK = Card(title="🔐 Allow Ellen to use gmail?", lines=(CardLine("To", "marco@example.com"),))


def req_n(i, **kw):
    return CardRequest(kind="tool", who="Ellen", facts={"tool": "send", "n": i},
                       fallback=Card(title=f"fallback {i}"), **kw)


REQ = CardRequest(kind="tool", who="Ellen", facts={"tool": "send", "to": "marco@example.com"},
                  fallback=FALLBACK)


@pytest.fixture(autouse=True)
def _fresh_cache():
    clear_cache()
    yield
    clear_cache()


class Stub:
    def __init__(self, replies=(VALID_REPLY,), delay=0.0, hang=False):
        self.replies = list(replies)
        self.delay = delay
        self.hang = hang
        self.calls = 0
        self.running = 0
        self.max_concurrent = 0
        self._entered = asyncio.Event()
        self._want = 0

    async def __call__(self, system, user):
        self.calls += 1
        self.running += 1
        self.max_concurrent = max(self.max_concurrent, self.running)
        if self.running >= self._want:
            self._entered.set()
        try:
            if self.hang:
                await asyncio.Event().wait()
            if self.delay:
                await asyncio.sleep(self.delay)
            return self.replies[min(self.calls, len(self.replies)) - 1]
        finally:
            self.running -= 1

    async def entered(self, n):
        self._want = n
        if self.running >= n:
            return
        self._entered.clear()
        await asyncio.wait_for(self._entered.wait(), 5)


@pytest.fixture
def stub_ask(monkeypatch):
    stub = Stub()
    monkeypatch.setattr(approval_card, "_ask", stub)
    return stub


@pytest.fixture
def stub_ask_hangs(monkeypatch):
    stub = Stub(hang=True)
    monkeypatch.setattr(approval_card, "_ask", stub)
    return stub


@pytest.fixture
def stub_ask_invalid(monkeypatch):
    stub = Stub(replies=("not json",))
    monkeypatch.setattr(approval_card, "_ask", stub)
    return stub


@pytest.fixture
def stub_ask_slow_invalid(monkeypatch):
    stub = Stub(replies=("not json",), delay=2.0)
    monkeypatch.setattr(approval_card, "_ask", stub)
    return stub


async def test_a_valid_reply_becomes_the_card(stub_ask):
    card = await write_card(REQ)
    assert card.title == "🔐 Allow Ellen to send an email to Marco?"


async def test_timeout_returns_the_fallback(stub_ask_hangs):
    t0 = time.monotonic()
    card = await write_card(replace(REQ, budget_s=0.2))
    assert card is REQ.fallback and time.monotonic() - t0 < 0.5


async def test_one_retry_for_an_invalid_reply_then_fallback(stub_ask_invalid):
    assert await write_card(REQ) is REQ.fallback and stub_ask_invalid.calls == 2


async def test_a_retry_can_recover(monkeypatch):
    stub = Stub(replies=("not json", VALID_REPLY))
    monkeypatch.setattr(approval_card, "_ask", stub)
    card = await write_card(REQ)
    assert stub.calls == 2 and card.title.startswith("🔐 Allow Ellen to ")


async def test_no_retry_when_less_than_six_seconds_remain(stub_ask_slow_invalid):
    req = replace(REQ, budget_s=7.0)
    assert await write_card(req) is req.fallback and stub_ask_slow_invalid.calls == 1  # first reply after 2 s


async def test_a_backend_error_returns_the_fallback(monkeypatch):
    async def boom(system, user):
        raise RuntimeError("cli exploded")
    monkeypatch.setattr(approval_card, "_ask", boom)
    assert await write_card(REQ) is REQ.fallback


async def test_a_pathologically_nested_reply_is_invalid_and_retried(monkeypatch):
    nested = '{"a":' * 100_000 + "1" + "}" * 100_000
    with pytest.raises(RecursionError):
        json.loads(nested)                                           # the reply really is hostile
    stub = Stub(replies=(nested,))
    monkeypatch.setattr(approval_card, "_ask", stub)
    assert await write_card(REQ) is REQ.fallback and stub.calls == 2


async def test_a_fenced_reply_becomes_the_card(monkeypatch):
    stub = Stub(replies=(f"```json\n{VALID_REPLY}\n```",))
    monkeypatch.setattr(approval_card, "_ask", stub)
    card = await write_card(REQ)
    assert stub.calls == 1 and card.title == "🔐 Allow Ellen to send an email to Marco?"


async def test_a_reply_with_a_leading_sentence_becomes_the_card(monkeypatch):
    stub = Stub(replies=(f"Here is the card: {VALID_REPLY} Hope that helps.",))
    monkeypatch.setattr(approval_card, "_ask", stub)
    assert (await write_card(REQ)).title == "🔐 Allow Ellen to send an email to Marco?"


def test_a_reply_without_braces_is_not_a_card():
    assert approval_card.card_from_reply("no card here", who="Ellen") is None
    assert approval_card.card_from_reply("} backwards {", who="Ellen") is None


async def test_the_failure_log_carries_the_message(monkeypatch, caplog):
    async def boom(system, user):
        raise RuntimeError("cli exploded")
    monkeypatch.setattr(approval_card, "_ask", boom)
    with caplog.at_level("WARNING", logger="approval_card"):
        assert await write_card(REQ) is REQ.fallback
    assert "RuntimeError: cli exploded" in caplog.text


async def test_waiting_for_a_slot_counts_against_the_budget(stub_ask_hangs):
    holders = [asyncio.create_task(write_card(replace(req_n(i), budget_s=30))) for i in range(3)]
    await stub_ask_hangs.entered(3)                                  # all three slots now held
    late = replace(req_n(9), budget_s=0.3)
    t0 = time.monotonic()
    card = await write_card(late)
    assert card is late.fallback and time.monotonic() - t0 < 0.45    # its own budget, not after a slot frees
    assert stub_ask_hangs.max_concurrent == 3
    for h in holders:
        h.cancel()
    await asyncio.gather(*holders, return_exceptions=True)


async def test_identical_facts_reuse_the_cached_card(stub_ask):
    await write_card(REQ)
    await write_card(REQ)
    assert stub_ask.calls == 1


async def test_a_cache_hit_uses_this_requests_who_and_title(stub_ask):
    await write_card(REQ)
    other = replace(REQ, who="Alex", title="🔐 Uninstall gmail: erase its data too?")
    card = await write_card(other)
    assert stub_ask.calls == 1 and card.title == "🔐 Uninstall gmail: erase its data too?"
    card2 = await write_card(replace(REQ, who="Alex"))
    assert card2.title.startswith("🔐 Allow Alex to ")


async def test_a_failed_request_is_not_cached(monkeypatch):
    stub = Stub(replies=("not json", "not json", VALID_REPLY))
    monkeypatch.setattr(approval_card, "_ask", stub)
    assert await write_card(REQ) is REQ.fallback
    assert (await write_card(REQ)).title.startswith("🔐 Allow Ellen to ")


async def test_cache_key_includes_the_model(stub_ask, monkeypatch):
    await write_card(REQ)
    monkeypatch.setattr(approval_card, "MODEL_SHORTNAME", "haiku")
    await write_card(REQ)
    assert stub_ask.calls == 2


async def test_the_cache_is_bounded(stub_ask, monkeypatch):
    monkeypatch.setattr(approval_card, "CACHE_SIZE", 2)
    for i in range(3):
        await write_card(req_n(i))
    await write_card(req_n(0))                                      # evicted, asked again
    assert stub_ask.calls == 4


async def test_the_cache_expires(stub_ask, monkeypatch):
    monkeypatch.setattr(approval_card, "CACHE_TTL_S", 0.0)
    await write_card(REQ)
    await write_card(REQ)
    assert stub_ask.calls == 2


def test_facts_for_the_model_are_bounded():
    wide_schema = {"type": "object", "properties": {f"p{i}": {"type": "string", "description": "d" * 60}
                                                    for i in range(400)}}
    deep = cur = {}
    for _ in range(20):
        cur["n"] = {}
        cur = cur["n"]
    big = {"arguments": {"body": "x" * 50_000, "items": list(range(500)), "deep": deep},
           "tool_description": "d" * 9000, "input_schema": wide_schema}
    out = approval_card.facts_json(big)
    assert len(out) <= approval_card.FACTS_JSON_MAX
    parsed = json.loads(out)
    assert len(parsed["arguments"]["items"]) <= approval_card.FACTS_LIST_MAX + 1   # + one "…N more" marker


def test_a_wide_schema_alone_is_cut_as_text():
    wide = {"properties": {f"p{i}": {"type": "string"} for i in range(2000)}}
    parsed = json.loads(approval_card.facts_json({"input_schema": wide}))
    assert isinstance(parsed["input_schema"], str)
    assert len(parsed["input_schema"]) <= approval_card.SCHEMA_JSON_MAX + 30


def test_many_strings_at_the_per_string_cap_still_fit():
    args = {f"k{i}": "x" * 4000 for i in range(6)}                  # 24 075 characters before the final reduction
    out = approval_card.facts_json({"arguments": args})
    assert len(out) <= approval_card.FACTS_JSON_MAX and json.loads(out)


def test_an_accepted_huge_install_terminates_within_the_cap():
    plugins = [{"name": f"pl{i}", "version": "1.0.0",
                "protected_tools": [{"name": chr(97 + j % 26) + str(j), "summary": None} for j in range(50)]}
               for i in range(9)]
    t0 = time.monotonic()
    out = approval_card.facts_json({"kind": "specialist_install", "requested_by": "Ellen",
                                    "bundled_plugins": plugins})
    assert time.monotonic() - t0 < 1.0 and len(out) <= approval_card.FACTS_JSON_MAX and json.loads(out)


def test_a_wide_mapping_is_cut():
    parsed = json.loads(approval_card.facts_json({"arguments": {f"k{i:04d}": i for i in range(3000)}}))
    assert len(parsed["arguments"]) <= approval_card.FACTS_LIST_MAX + 1


def test_the_terminal_reduction_stays_valid_json_when_escaping_expands_the_text():
    # Quotes double in size once escaped; the last-resort cut must still fit.
    plugins = [{"name": '"' * 4000, "protected_tools": ['"' * 4000] * 50} for _ in range(9)]
    out = approval_card.facts_json({"kind": "specialist_install", "requested_by": "Ellen",
                                    "bundled_plugins": plugins})
    parsed = json.loads(out)
    assert len(out) <= approval_card.FACTS_JSON_MAX and parsed["kind"] == "specialist_install"


def test_lone_surrogates_do_not_reach_the_model():
    out = approval_card.facts_json({"arguments": {"body": "a\ud800b"}})
    out.encode("utf-8")                                              # must not raise


async def test_write_card_adds_the_request_note_to_any_card(monkeypatch):
    """#1791: the request's note is the last line of whatever card is
    returned -- model-written, timeout fallback or exception fallback -- as a
    marked line with no label (no bold entity of its own)."""
    note = "Casa could not check these details."
    req = replace(REQ, note=note)
    expected = CardLine("", note, True)

    monkeypatch.setattr(approval_card, "_ask", Stub())
    card = await write_card(req)
    assert card.action and card.lines[-1] == expected

    clear_cache()
    monkeypatch.setattr(approval_card, "_ask", Stub(hang=True))
    card = await write_card(replace(req, budget_s=0.05))
    assert card.lines[:-1] == FALLBACK.lines and card.lines[-1] == expected

    async def boom(system, user):
        raise RuntimeError("backend down")
    monkeypatch.setattr(approval_card, "_ask", boom)
    card = await write_card(req)
    assert card.lines[:-1] == FALLBACK.lines and card.lines[-1] == expected
    text, ents = approval_card.render_card(card)
    assert text.endswith("\n⚠️ " + note) and len(ents) == 2      # title + "To:"


# --- A lookup beside the writer: its lines lead the card, and never reach the model ---------

LINE = CardLine("Account", "Savings, ING")
NOTE = "Casa could not check these details."


class Recording(Stub):
    """A stub that also keeps what the model was sent."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.prompts = []

    async def __call__(self, system, user):
        self.prompts.append((system, user))
        return await super().__call__(system, user)


def _lookup(*lines, delay=0.0, started=None, done=None, raises=None, saw=None):
    async def run():
        if started is not None:
            started.set()
        try:
            if delay:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            if saw is not None:
                saw.append("cancelled")
            raise
        if raises is not None:
            raise raises
        if done is not None:
            done.set()
        return tuple(lines)
    return run


def _failing_ask(monkeypatch):
    async def boom(system, user):
        raise RuntimeError("backend down")
    monkeypatch.setattr(approval_card, "_ask", boom)


async def test_the_lookup_runs_beside_the_writer(monkeypatch):
    gate, started, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def held(system, user):
        await gate.wait()
        return VALID_REPLY
    monkeypatch.setattr(approval_card, "_ask", held)
    task = asyncio.ensure_future(write_card(replace(REQ, lookup=_lookup(LINE, started=started, done=done))))
    await asyncio.wait_for(done.wait(), 2)
    assert started.is_set() and not task.done()      # the lookup began and ended while the writer waited
    gate.set()
    card = await task
    clear_cache()
    monkeypatch.setattr(approval_card, "_ask", Stub())
    plain = await write_card(REQ)
    assert card.lead == (LINE,) and card == replace(plain, lead=(LINE,))


async def test_a_fast_writer_waits_for_the_lookup(stub_ask):
    card = await write_card(replace(REQ, lookup=_lookup(LINE, delay=0.3)))
    assert card.lead == (LINE,)


async def test_the_writer_gets_the_same_prompt_with_and_without_a_lookup(monkeypatch):
    stub = Recording()
    monkeypatch.setattr(approval_card, "_ask", stub)
    await write_card(REQ)
    clear_cache()
    card = await write_card(replace(REQ, lookup=_lookup(CardLine("Account", "ZZZ-LOOKUP"))))
    assert card.lead == (CardLine("Account", "ZZZ-LOOKUP"),)
    assert stub.calls == 2 and stub.prompts[0] == stub.prompts[1]
    assert all("ZZZ-LOOKUP" not in part for pair in stub.prompts for part in pair)


async def test_a_cached_reply_takes_the_fresh_lookup_lines(stub_ask):
    first = await write_card(replace(REQ, lookup=_lookup(CardLine("Account", "first"))))
    second = await write_card(replace(REQ, lookup=_lookup(CardLine("Account", "second"))))
    assert stub_ask.calls == 1
    assert first.lead == (CardLine("Account", "first"),)
    assert second.lead == (CardLine("Account", "second"),)


async def test_the_lookup_lines_lead_the_model_card(stub_ask):
    plain = await write_card(REQ)
    card = await write_card(replace(REQ, lookup=_lookup(LINE, CardLine("Bank", "ING"))))
    assert card.lead == (LINE, CardLine("Bank", "ING")) and card.lines == plain.lines
    assert card == replace(plain, lead=card.lead)


async def test_the_lookup_lines_lead_the_fallback_card(monkeypatch):
    _failing_ask(monkeypatch)
    card = await write_card(replace(REQ, lookup=_lookup(LINE)))
    assert card == replace(FALLBACK, lead=(LINE,))


async def test_the_note_stays_last(stub_ask):
    card = await write_card(replace(REQ, note=NOTE, lookup=_lookup(LINE)))
    assert card.lines[-1] == CardLine("", NOTE, True) and card.lead == (LINE,)
    assert render_card(card)[0].endswith("⚠️ " + NOTE)


@pytest.mark.parametrize("lookup", ["raises", "returns_nothing"])
@pytest.mark.parametrize("writer", ["model", "fallback"])
async def test_a_lookup_without_lines_leaves_todays_card(monkeypatch, lookup, writer):
    def arm():
        clear_cache()
        if writer == "model":
            monkeypatch.setattr(approval_card, "_ask", Stub())
        else:
            _failing_ask(monkeypatch)
    arm()
    plain = await write_card(replace(REQ, note=NOTE))
    arm()
    run = _lookup(raises=ValueError("plugin broke")) if lookup == "raises" else _lookup()
    card = await write_card(replace(REQ, note=NOTE, lookup=run))
    assert card == plain
    assert render_card(card)[0] == render_card(plain)[0]
    assert ([(e.type, e.offset, e.length) for e in render_card(card)[1]]
            == [(e.type, e.offset, e.length) for e in render_card(plain)[1]])


FULL_REPLY = json.dumps({
    "action": "a" * 80, "summary": "s" * 240,
    "lines": [{"label": "L" * 32, "value": "v" * 600, "sensitive": False}] * 5,
})


async def test_a_full_card_loses_lead_lines_not_its_own(monkeypatch):
    monkeypatch.setattr(approval_card, "_ask", Stub(replies=(FULL_REPLY,)))
    plain = await write_card(replace(REQ, note=NOTE))
    leads = tuple(CardLine(f"Lead {i}", "🏦" * 120) for i in range(3))
    card = await write_card(replace(REQ, note=NOTE, lookup=_lookup(*leads)))
    assert utf16_len(render_card(card)[0]) <= 3900
    assert replace(card, lead=()) == plain                      # nothing of its own was cut
    fits = [n for n in range(4) if utf16_len(render_card(replace(plain, lead=leads[:n]))[0]) <= 3900]
    assert card.lead == leads[:max(fits)] and 0 < len(card.lead) < 3


async def test_the_note_counts_toward_the_first_ceiling(monkeypatch):
    lead = None
    for who_len in range(150, 400):       # find a card that is exactly at the ceiling before the note
        who = "E" * who_len
        model = card_from_reply(FULL_REPLY, who=who)
        for value_len in range(1, 121):
            candidate = CardLine("Account", "x" * value_len)
            if utf16_len(render_card(replace(model, lead=(candidate,)))[0]) == 3900:
                lead = candidate
                break
        if lead is not None:
            break
    assert lead is not None
    req = replace(REQ, who=who, note=NOTE, lookup=_lookup(lead))
    noted = replace(model, lead=(lead,), lines=model.lines + (CardLine("", NOTE, True),))
    assert utf16_len(render_card(noted)[0]) > 3900               # ... and over it once the note is added
    monkeypatch.setattr(approval_card, "_ask", Stub(replies=(FULL_REPLY,)))
    card = await write_card(req)
    assert card.lead == () and card.lines[-1] == CardLine("", NOTE, True)
    assert card.lines[:-1] == model.lines


async def test_cancelling_write_card_cancels_the_lookup(stub_ask_hangs):
    saw, started = [], asyncio.Event()
    task = asyncio.ensure_future(write_card(replace(REQ, lookup=_lookup(LINE, delay=30, started=started, saw=saw))))
    await asyncio.wait_for(started.wait(), 2)
    await stub_ask_hangs.entered(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert saw == ["cancelled"]
