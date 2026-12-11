"""#1378: a caption on a file sent to the default agent is the operator's
instruction for that file. The file is stored as before; then ONE ordinary turn
of the default agent runs, admitted exactly as a text message is — the caption
verbatim as the operator's words, the file's facts as Casa's note on a reserved
key, the file armed as the turn's own. Casa decides only whether there is a
caption; what it asks is the model's to judge (operator ruling, 2026-10-09).
A file with no caption keeps the stored-and-acknowledged path.
"""
from __future__ import annotations

import asyncio
import os
import types
from types import SimpleNamespace as NS

import pytest

import agent_inbox as ai
from provenance import sanitize_external_context
from notes_harness import _agent, _turn
from telegram_reply_harness import OPERATOR, _channel, _FakeBot  # noqa: F401
from test_inbound_files import PDF, _doc, _msg
from test_telegram_new_reset import _drain_bus

pytestmark = pytest.mark.asyncio

CAPTION = "  add it to the invoices  "


class _Sched:
    def add_job(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def _clean_inbox():
    ai._reset_for_tests()
    yield
    ai._reset_for_tests()


@pytest.fixture
async def wired(tmp_path, monkeypatch):
    await ai.wire(_Sched(), str(tmp_path / "agent-inbox"), role="assistant")

    async def fetch(bot, file_id, cap):
        return PDF
    monkeypatch.setattr(ai, "fetch_telegram_file", fetch)
    return ai.get_inbox("assistant")


def _file_msg(caption=None, *, media_group_id=None, document=None, **over):
    m = _msg(chat_id=OPERATOR, user_id=OPERATOR,
             document=document or _doc("invoice-0912.pdf"), **over)
    m.caption = caption
    m.media_group_id = media_group_id
    return m


class _Bot(_FakeBot):
    def __init__(self):
        super().__init__()
        self.texts: list[str] = []

    async def send_message(self, **kw):
        self.texts.append(kw.get("text"))
        return NS(message_id=len(self.texts))


def _ch():
    ch, bus = _channel()
    ch._app = types.SimpleNamespace(bot=_Bot())
    return ch, bus


async def test_a_captioned_file_is_stored_and_runs_one_turn_with_the_caption_verbatim(wired):
    ch, bus = _ch()
    await ch._on_non_text_message(NS(message=_file_msg(CAPTION)))
    [stored] = wired.list_files()
    assert stored.display_name == "invoice-0912.pdf"
    [turn] = await _drain_bus(bus)
    assert turn.target == "assistant" and turn.channel == "telegram"
    assert turn.content == CAPTION                     # the operator's words, untouched
    assert ch._app.bot.texts == []                     # the turn's reply replaces the ack
    assert ch._app.bot.reactions == [(OPERATOR, 7)]    # and the file gets its 👍
    rf = turn.context["_received_file"]
    path = os.path.join(wired.ready_dir, stored.name)
    assert rf["files"] == [{"path": path, "name": "invoice-0912.pdf"}]
    for fact in ("invoice-0912.pdf", "PDF", path, "caption"):
        assert fact in rf["note"], fact
    # admitted as the operator's own text turn is
    assert turn.context["_operator_turn"] is True
    assert turn.context["chat_id"] == str(OPERATOR)
    assert turn.trusted_user_origin is not None


_CANNOT_OPEN = ("You cannot open this kind with Read; to use it, pass it to a "
                "plugin tool with share_inbound_file.")


async def test_a_captioned_office_files_note_says_read_cannot_open_it(wired, monkeypatch):
    from test_agent_inbox import OFFICE

    async def fetch(bot, file_id, cap):
        return OFFICE
    monkeypatch.setattr(ai, "fetch_telegram_file", fetch)
    ch, bus = _ch()
    await ch._on_non_text_message(NS(message=_file_msg(
        CAPTION, document=_doc("notes.docx"))))
    [stored] = wired.list_files()
    [turn] = await _drain_bus(bus)
    assert turn.content == CAPTION                     # the operator's words, untouched
    rf = turn.context["_received_file"]
    assert rf["files"] == [{"path": stored.path, "name": "notes.docx"}]
    assert stored.path in rf["note"] and rf["note"].endswith(_CANNOT_OPEN)


async def test_an_albums_note_names_the_file_read_cannot_open():
    from channels.telegram import caption_file_note
    note = caption_file_note([("a.pdf", "PDF", "1 KB", "/r/1-a.pdf"),
                              ("b.docx", "DOCX", "1 KB", "/r/2-b.docx")], album=True)
    assert note.count(_CANNOT_OPEN) == 1 and note.endswith(f" b.docx: {_CANNOT_OPEN}")


async def test_a_captioned_pdfs_note_says_nothing_of_read(wired):
    ch, bus = _ch()
    await ch._on_non_text_message(NS(message=_file_msg(CAPTION)))
    [stored] = wired.list_files()
    [turn] = await _drain_bus(bus)
    note = turn.context["_received_file"]["note"]
    # Everything after the file's facts, to the end: nothing follows it.
    assert note.startswith("The person sent a file with this message: ")
    assert note.endswith(
        f"). It is in your inbox at {stored.path}; that path is for your tools, "
        "not for your reply. Their message is the caption they wrote on the file.")


@pytest.mark.parametrize("caption", [None, "", "   \n"])
async def test_a_file_without_a_caption_is_acknowledged_and_runs_no_turn(wired, caption):
    ch, bus = _ch()
    await ch._on_non_text_message(NS(message=_file_msg(caption)))
    assert await _drain_bus(bus) == []
    assert ch._app.bot.texts == [] and ch._app.bot.reactions == [(OPERATOR, 7)]
    assert len(wired.list_files()) == 1


async def test_a_refused_upload_with_a_caption_runs_no_turn(wired):
    ch, bus = _ch()
    big = _doc("huge.pdf", size=ai.CAP_BYTES + 1)
    await ch._on_non_text_message(NS(message=_file_msg(CAPTION, document=big)))
    assert await _drain_bus(bus) == []
    [refusal] = ch._app.bot.texts
    assert "more than" in refusal
    assert wired.list_files() == []


async def test_a_rate_limited_caption_falls_back_to_the_acknowledgement(wired):
    ch, bus = _ch()
    ch._rate_limiter = NS(enabled=True,
                          check=lambda key: NS(allowed=False, should_notify=False))
    await ch._on_non_text_message(NS(message=_file_msg(CAPTION)))
    assert await _drain_bus(bus) == []
    [ack] = ch._app.bot.texts
    assert ack.startswith("Got invoice-0912.pdf")       # stored, and said so
    assert ch._app.bot.reactions == []                  # a 👍 alone would read "on it"


async def test_a_caption_turn_no_queue_took_falls_back_to_the_acknowledgement(wired):
    """Round 1 (Terra): the bus drops a message for an unregistered target in
    silence; the caption path must then acknowledge, not go quiet."""
    ch, bus = _ch()
    bus.queues.pop("assistant")
    await ch._on_non_text_message(NS(message=_file_msg(CAPTION)))
    [ack] = ch._app.bot.texts
    assert ack.startswith("Got invoice-0912.pdf")
    assert ch._app.bot.reactions == []
    assert len(wired.list_files()) == 1


async def test_the_caption_turn_waits_for_the_chats_serial_lock(wired):
    """The same admission as a text message: a turn already holding the chat's
    lock (a /new reset, say) finishes before the caption's turn is queued."""
    ch, bus = _ch()
    lock = ch._chat_serial_locks.setdefault(str(OPERATOR), asyncio.Lock())
    await lock.acquire()
    task = asyncio.create_task(ch._on_non_text_message(NS(message=_file_msg(CAPTION))))
    for _ in range(500):                  # until it finishes or queues on the lock
        if task.done() or getattr(lock, "_waiters", None):
            break
        await asyncio.sleep(0.01)
    assert wired.list_files()             # stored before it waits
    assert not task.done()
    assert await _drain_bus(bus) == []
    lock.release()
    await task
    assert [m.content for m in await _drain_bus(bus)] == [CAPTION]


async def test_an_album_turn_names_every_kept_file_of_the_album(wired):
    """#1379: an album's caption is about the album — one turn over its files,
    and no acknowledgement beside her reply."""
    ch, bus = _ch()
    ch.ALBUM_SETTLE_S = 0.05
    await asyncio.gather(
        ch._on_non_text_message(NS(message=_file_msg(
            "file these", media_group_id="g1", document=_doc("a.pdf")))),
        ch._on_non_text_message(NS(message=_file_msg(
            None, media_group_id="g1", document=_doc("b.pdf")))))
    [turn] = await _drain_bus(bus)
    assert [f["name"] for f in turn.context["_received_file"]["files"]] == ["a.pdf", "b.pdf"]
    assert "2 files together" in turn.context["_received_file"]["note"]
    assert ch._app.bot.texts == [] and len(ch._app.bot.reactions) == 1   # one for the album


async def test_no_external_context_can_set_the_received_file():
    assert "_received_file" not in sanitize_external_context(
        {"_received_file": {"files": [{"path": "/x", "name": "x"}], "note": "n"},
         "chat_id": "1"})


async def test_the_turn_carries_casas_note_and_owes_its_own_file(tmp_path, monkeypatch):
    """The agent side: the note rides in the Casa notes block (stripped on
    readback), the operator's words stay raw, and the turn's scope is armed
    over that one file."""
    import chat_notes
    from output_boundary import TurnScope
    from timekeeping import split_time_envelope
    chat_notes.reset()
    agent = _agent(tmp_path)
    rf = {"files": [{"path": "/data/agent-inbox/assistant/ready/1-ab.pdf",
                     "name": "invoice.pdf"}],
          "note": "The person sent a file with this message: invoice.pdf (PDF, 1 KB)."}
    query = await _turn(agent, text=CAPTION, _received_file=rf)
    assert "<casa_notes>\n" + rf["note"] + "\n</casa_notes>\n\n" + CAPTION in query
    assert split_time_envelope(query)[1] == CAPTION
    msg = NS(id="m", channel="telegram", type=NS(value="channel_in"),
             context={"cid": "c", "_received_file": rf})
    scope = TurnScope.mint(msg, NS(role="assistant", character=NS(name="Ellen")))
    [ob] = [o for o in scope.obligations if type(o).__name__ == "ReadBeforeDescribe"]
    assert ob.source == "own" and [n for _, n in ob.files] == ["invoice.pdf"]
    plain = TurnScope.mint(NS(id="m", channel="telegram", type=NS(value="channel_in"),
                              context={"cid": "c"}),
                           NS(role="assistant", character=NS(name="Ellen")))
    assert not [o for o in plain.obligations if type(o).__name__ == "ReadBeforeDescribe"]
