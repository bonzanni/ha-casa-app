"""A message an agent sends with ``send_message`` is kept in memory.

The text of a ``send_message`` call is a tool argument, so the fold that
captures an agent's own messages never sees it. A turn that captures into
memory keeps it where the tool sends it (``tools._keep_sent`` through
``TurnScope.capture_sent`` into ``Agent._TurnCapture.sent``), as one of the
turn's own messages. Real turns (``Agent.handle_message`` with a scripted
SDK client that calls the real tool inside the response stream) against a
real SQLite store.
"""
from __future__ import annotations

import pytest

import tools
from bus import BusMessage, MessageType
from channels import DeliveryOutcome
from memory import capture
from memory.store import MemoryStore
from output_boundary import InheritedNote, TurnScope
from test_agent_process import _person_typed
from test_buffered_closing_silence import (
    ROLE, _Factory, _Hook, _mk_assistant, _resident, _run, _send,
)
from test_memory_capture import BOT, events


OPTIONS = "Here are the five options: one, two, three, four, five."


@pytest.fixture
def mem(tmp_path, monkeypatch):
    store = MemoryStore(str(tmp_path / "memory"))
    assert store.open() is True, store.unavailable_reason
    monkeypatch.setitem(capture._wiring, "store", store)
    monkeypatch.setitem(capture._wiring, "notify", None)
    monkeypatch.setattr(capture, "_noticed", set())
    monkeypatch.setattr(capture, "_background", set())
    monkeypatch.setattr(capture, "_drain", [None])
    return store


def _typed(text: str = "What are my options?", channel: str = "telegram",
           ) -> BusMessage:
    msg = BusMessage(
        type=MessageType.CHANNEL_IN, source=channel, target=ROLE,
        content=text, channel=channel,
        context={"chat_id": "123", "user_id": 9001, "message_id": "501",
                 "cid": "typed-1", "_origin_route": "telegram",
                 "_origin_clearance": "private", "_operator_turn": True,
                 "_tg_bot": BOT})
    msg.trusted_user_origin = _person_typed()
    return msg


async def _turn(tmp_path, monkeypatch, script, *, msg=None,
                outcome=DeliveryOutcome.DELIVERED):
    agent, stub = await _resident(tmp_path, outcome)
    try:
        await _run(agent, msg or _typed(), _Factory([script]), monkeypatch)
    finally:
        await agent.aclose()
    return stub


def _own(store) -> list[str]:
    """The agent's side of the saved conversation, in order."""
    return [e["text"] for e in events(store) if e["speaker_kind"] == "resident"]


async def test_a_sent_message_is_kept_between_the_turns_own_words(
        mem, tmp_path, monkeypatch):
    results: list = []
    stub = await _turn(tmp_path, monkeypatch, [
        _mk_assistant("Let me look."), _send(results, message=OPTIONS),
        _mk_assistant("Sent you the options.")])
    assert not results[0].get("is_error") and OPTIONS in stub.tool_sends()[0]
    assert _own(mem) == ["Let me look.", OPTIONS, "Sent you the options."]


async def test_it_is_kept_like_the_turns_own_message(mem, tmp_path, monkeypatch):
    """Same role, channel, speaker, floor and rule as the words beside it,
    and an event of its own."""
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _mk_assistant("Let me look."), _send(results, message=OPTIONS)])
    said, sent = [e for e in events(mem) if e["speaker_kind"] == "resident"]
    assert (said["text"], sent["text"]) == ("Let me look.", OPTIONS)
    for field in ("role", "channel", "speaker_id", "origin_kind", "origin_tier",
                  "eligibility"):
        assert sent[field] == said[field], field
    assert sent["source_key"] != said["source_key"]


def _scheduled_delivery() -> BusMessage:
    """A schedule's turn in his chat, with the mark its delivery stamps."""
    return BusMessage(
        type=MessageType.SCHEDULED, source="scheduler", target=ROLE,
        content="Run the bins reminder.", channel="telegram",
        context={"chat_id": "123", "cid": "sched-1",
                 "_scheduled_delivery": True, "_origin_route": "telegram",
                 "_origin_clearance": "private"})


async def test_a_scheduled_turn_that_only_sends_and_ends_in_silence_keeps_it_once(
        mem, tmp_path, monkeypatch):
    results: list = []
    stub = await _turn(tmp_path, monkeypatch, [
        _send(results, message="Bins go out tonight."),
        _mk_assistant("<silent/>")], msg=_scheduled_delivery())
    assert stub.final_texts() == [] and len(stub.tool_sends()) == 1
    kept = [e for e in events(mem) if e["text"] == "Bins go out tonight."]
    assert len(kept) == 1
    assert (kept[0]["speaker_kind"], kept[0]["origin_kind"]) == (
        "resident", "scheduled")


def _init(sid: str):
    from claude_agent_sdk import SystemMessage
    return SystemMessage(subtype="init", data={"session_id": sid})


async def test_a_sent_message_is_filed_under_the_session_the_stream_named(
        mem, tmp_path, monkeypatch):
    """The memory writer reads a session's earlier events as context, so a
    sent message carries the session of the turn it was sent in."""
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _init("sid-live"), _mk_assistant("Let me send that."),   # names no session
        _send(results, message=OPTIONS), _mk_assistant("Ok.")])
    (sent,) = [e for e in events(mem) if e["text"] == OPTIONS]
    assert sent["session_id"] == "sid-live"


async def test_its_session_does_not_wait_for_the_runs_row_to_take_the_name(
        mem, tmp_path, monkeypatch):
    """A retry announces another session; the run's row may not have taken
    the name yet (a write that waits or fails), and the message sent then is
    still filed under the session it was sent in."""
    from memory import transcript_runs

    async def not_written(self, session_id):
        return None
    monkeypatch.setattr(transcript_runs.Run, "name", not_written)
    results: list = []
    agent, _stub = await _resident(tmp_path)
    try:
        await _run(agent, _typed(), _Factory([
            [_init("sid-1"), _mk_assistant("first try"), ConnectionError("broken")],
            [_init("sid-2"), _send(results, message=OPTIONS), _mk_assistant("Ok.")],
        ]), monkeypatch)
    finally:
        await agent.aclose()
    (sent,) = [e for e in events(mem) if e["text"] == OPTIONS]
    assert sent["session_id"] == "sid-2"


async def test_a_sent_message_is_one_of_the_captures_the_turns_run_owes(
        mem, tmp_path, monkeypatch):
    """A sent message that could not be made durable leaves the turn's run
    unconfirmed, so its transcript is kept, as for the turn's own text."""
    from memory import transcript_runs
    from test_transcript_confirmation import rows
    real = capture.record

    async def record(item):
        return None if item.text == OPTIONS else await real(item)
    monkeypatch.setattr(capture, "record", record)
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _send(results, message=OPTIONS), _mk_assistant("Ok.")])
    await transcript_runs.settle()
    assert not results[0].get("is_error")
    (row,) = rows(mem)
    assert row["confirmed_at"] is None


async def test_a_turn_whose_sent_message_was_kept_is_confirmed(
        mem, tmp_path, monkeypatch):
    """The control of the case above: the same turn with every capture
    kept, the sent message included, confirms its run."""
    from memory import transcript_runs
    from test_transcript_confirmation import rows
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _send(results, message=OPTIONS), _mk_assistant("Ok.")])
    await transcript_runs.settle()
    (row,) = rows(mem)
    assert row["confirmed_at"] is not None
    assert [e["speaker_kind"] for e in events(mem)] == [
        "operator", "resident", "resident"]


async def test_every_message_sent_is_kept_once_and_in_order(
        mem, tmp_path, monkeypatch):
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _send(results, message="First."), _send(results, message="Second."),
        _mk_assistant("Done.")])
    assert _own(mem) == ["First.", "Second.", "Done."]


async def test_the_models_text_is_kept_not_what_casa_put_before_it(
        mem, tmp_path, monkeypatch):
    """Memory holds the model's words; a line Casa adds at admission is the
    chat's, as for a reply."""
    seen: list = []

    async def _go():
        scope = tools._current_scope(tools._snapshot_origin())
        scope.arm(InheritedNote("Casa's line about a brief."))
        seen.append(await tools.send_message.handler(
            {"message": OPTIONS, "channel": "telegram"}))
    stub = await _turn(tmp_path, monkeypatch, [_Hook(_go), _mk_assistant("Ok.")])
    assert "Casa prefixed" in seen[0]["content"][0]["text"]
    assert "Casa's line about a brief." in stub.tool_sends()[0]
    assert _own(mem) == [OPTIONS, "Ok."]


async def test_a_send_the_channel_cannot_confirm_is_kept(
        mem, tmp_path, monkeypatch):
    """The tool tells the model the message was sent, so the conversation
    says so too."""
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _send(results, message=OPTIONS), _mk_assistant("Ok.")],
        outcome=None)
    assert not results[0].get("is_error")
    assert _own(mem) == [OPTIONS, "Ok."]


async def test_a_message_that_did_not_go_out_is_not_kept(
        mem, tmp_path, monkeypatch):
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _send(results, message=OPTIONS), _mk_assistant("That failed.")],
        outcome=DeliveryOutcome.NOT_DELIVERED)
    assert results[0].get("is_error")
    assert _own(mem) == ["That failed."]


async def test_a_send_that_raised_is_not_kept(mem, tmp_path, monkeypatch):
    results: list = []
    agent, stub = await _resident(tmp_path)
    stub.send.side_effect = RuntimeError("transport broke")
    try:
        await _run(agent, _typed(), _Factory([[
            _send(results, message=OPTIONS), _mk_assistant("That failed.")]]),
            monkeypatch)
    finally:
        await agent.aclose()
    assert results[0].get("is_error")
    assert _own(mem) == ["That failed."]


async def test_a_refused_send_is_not_kept(mem, tmp_path, monkeypatch):
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _send(results, channel="nosuch", message=OPTIONS),
        _mk_assistant("No such channel.")])
    assert results[0].get("is_error")
    assert _own(mem) == ["No such channel."]


async def test_a_blank_message_keeps_nothing(mem, tmp_path, monkeypatch):
    results: list = []
    await _turn(tmp_path, monkeypatch, [
        _send(results, message="   "), _mk_assistant("Ok.")])
    assert _own(mem) == ["Ok."]


async def test_a_turn_that_captures_nothing_keeps_nothing_it_sends(
        mem, tmp_path, monkeypatch, caplog):
    """A voice turn writes no memory (INV-MEM-005); what it sends to the
    chat follows the turn."""
    results: list = []
    stub = await _turn(tmp_path, monkeypatch, [
        _send(results, message=OPTIONS), _mk_assistant("Sent.")],
        msg=_typed(channel="voice"))
    assert not results[0].get("is_error") and len(stub.tool_sends()) == 1
    assert events(mem) == []
    assert "memory capture of a sent message failed" not in caplog.text


async def test_a_capture_failure_never_fails_the_send(
        mem, tmp_path, monkeypatch):
    seen: list = []

    async def _go():
        scope = tools._current_scope(tools._snapshot_origin())

        async def broken(text):
            asked.append(text)
            raise RuntimeError("store on fire")
        scope.capture_sent = broken
        seen.append(await tools.send_message.handler(
            {"message": OPTIONS, "channel": "telegram"}))
    asked: list = []
    stub = await _turn(tmp_path, monkeypatch, [_Hook(_go), _mk_assistant("Ok.")])
    assert asked == [OPTIONS]
    assert not seen[0].get("is_error") and len(stub.tool_sends()) == 1
    assert _own(mem) == ["Ok."]


def test_a_child_scope_does_not_inherit_the_turns_capture():
    """A delegated run's memory is its own seam's: its sends are not filed
    as the launching turn's words."""
    async def keep(_text):
        return None
    parent = TurnScope(id="t", cid="c", role=ROLE, display_name="Test",
                       channel="telegram", message_type="channel_in",
                       capture_sent=keep)
    for synchronous in (True, False):
        child = TurnScope.for_child(parent, "", synchronous=synchronous)
        assert child.capture_sent is None


# --- a specialist's main: turns Casa did not start, and its own lines ------------

from test_main_turns import (  # noqa: E402 — the main-session household
    ALEX_KEY, COMPLETION, SID, home, household, his_turn, init, result, said, text,
    user,
)
from role_tree import note_message  # noqa: E402


def _specialists(store) -> list[dict]:
    return [e for e in events(store) if e["speaker_kind"] == "specialist"]


async def _post(alex, message: str) -> dict:
    return await alex.in_session(lambda: tools.send_message.handler(
        {"message": message}))


async def test_a_post_in_a_turn_the_sdk_started_is_kept(mem, home):
    """A helper finishes, the SDK starts a turn in the main, and the agent
    posts its result with ``send_message``: the text it writes there is not
    shown and not captured, the message it posted is."""
    alex = home.alex
    await his_turn(home, alex, "file this", says="On it.")
    alex.sdk.feed(init(), user(origin=COMPLETION), text("thinking it over"))
    await alex.sdk.read()
    sent = await _post(alex, OPTIONS)
    assert "Error" not in sent["content"][0]["text"]
    alex.sdk.feed(text("posted."), result(origin=COMPLETION))
    await alex.sdk.read()
    assert said(alex.bot) == ["On it.", OPTIONS]
    assert [e["text"] for e in _specialists(mem)] == ["On it.", OPTIONS]


async def test_such_a_post_is_labelled_like_the_turns_own_message(mem, home):
    alex = home.alex
    await his_turn(home, alex, "file this", says="On it.")
    alex.sdk.feed(init(), user(origin=COMPLETION))
    await alex.sdk.read()
    await _post(alex, OPTIONS)
    alex.sdk.feed(result(origin=COMPLETION))
    await alex.sdk.read()
    said_, sent = _specialists(mem)
    for field in ("role", "channel", "speaker_id", "origin_tier", "eligibility"):
        assert sent[field] == said_[field], field
    assert sent["session_id"] == SID        # the chat's session, for the writer's window
    assert sent["origin_kind"] == "system"
    assert sent["source_key"] != said_["source_key"]


async def test_a_post_between_turns_is_kept(mem, home):
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    await _post(alex, "One more thing.")
    assert [e["text"] for e in _specialists(mem)] == ["hi", "One more thing."]


async def test_a_post_in_a_line_of_casas_is_kept_and_its_answer_is_not(mem, home):
    """The line is the main's first turn: its record is built before the
    ``init`` that names the session, and the post is filed under that
    session all the same. No transcript run is registered for it."""
    from test_main_turns import echo
    from test_transcript_confirmation import rows
    alex = home.alex
    await home.bus.send(note_message(alex.identity, "Ellen left a file for you."))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Noted."))
    await alex.sdk.read()
    await _post(alex, "Your report is ready.")
    alex.sdk.feed(text("Done."), result())
    await alex.finished()
    assert [(e["speaker_kind"], e["text"], e["session_id"]) for e in events(mem)] == [
        ("specialist", "Your report is ready.", SID)]
    assert rows(mem) == []


async def test_a_post_is_filed_under_the_session_its_main_last_announced(mem, home):
    """A main that starts a fresh session announces it at the turn's
    ``init``; the session registry learns of it only when the turn ends."""
    alex = home.alex
    await his_turn(home, alex, "file this", says="On it.")
    fresh = "7a1d2b3c-0000-4000-8000-00000000000f"
    assert home.registry.get(ALEX_KEY)["sdk_session_id"] == SID
    alex.sdk.feed(init(fresh), user(origin=COMPLETION))
    await alex.sdk.read()
    await _post(alex, OPTIONS)
    alex.sdk.feed(result(origin=COMPLETION))
    await alex.sdk.read()
    (sent,) = [e for e in _specialists(mem) if e["text"] == OPTIONS]
    assert sent["session_id"] == fresh
