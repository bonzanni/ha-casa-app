"""#1218 — the "hasn't opened" line counts only the files the turn
received, a hand-off of a file to a plugin
(``share_inbound_file``) acts on it, and every count names how its files were
armed: a turn with no file of its own never says "files you sent"
(coordinator ruling (A), 2026-10-03)."""
from __future__ import annotations

import os

import pytest

import agent as agent_mod
import agent_inbox as ai
import casa_handoff
import output_boundary as ob
import plugin_handoff as ph
import tools
from output_boundary import IntentKind as K

pytestmark = [pytest.mark.unit]

READY = "/data/agent-inbox/finance/ready/"
OWN = (READY + "1759500000000-b0b0.pdf", "B.pdf")
OLD = tuple((READY + f"17595000000{i:02d}-a{i:03d}.pdf", f"old-{i}.pdf") for i in range(16))
SENT = "files you sent"


def _scope(name="Alex"):
    return ob.TurnScope(id="t1", cid="c", role="assistant", display_name=name,
                        channel="telegram", message_type="channel_in")


def _listed(s, files):
    s.arm(ob.ReadBeforeDescribe(files=tuple(files)))


# --- a turn with a file of its own (T1, T2, T5) -------------------------------------------------

def test_an_own_file_turn_that_listed_the_inbox_and_handed_its_file_off_carries_no_line():
    s = _scope()
    s.receive_files((OWN,))
    _listed(s, (OWN, *OLD))                                  # the inbox holds 17
    s.note_handed_off(OWN[0])
    assert s.admit(K.FINAL_REPLY, "Filed B.").annotations == ()


def test_an_own_file_turn_that_neither_read_nor_handed_off_names_only_its_own_file():
    s = _scope()
    s.receive_files((OWN,))
    _listed(s, (OWN, *OLD))
    assert s.admit(K.FINAL_REPLY, "Filed B.").annotations == (
        "(Alex hasn't opened “B.pdf”.)",)
    a = s.admit(K.STORED, "later")
    assert a.note == "(Alex wrote this without opening “B.pdf”.)"


def test_an_own_file_turn_is_neither_widened_nor_discharged_by_another_inbox_file():
    s = _scope()
    s.receive_files((OWN,))
    other = OLD[0][0]
    s.note_read_attempt(other, display_name="old-0.pdf")
    s.note_read_ok(other)
    s.note_handed_off(OLD[1][0])
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened “B.pdf”.)",)
    s.note_read_ok(OWN[0])
    assert s.admit(K.FINAL_REPLY, "x").annotations == ()


def test_own_files_received_after_a_listing_replace_the_listing():
    s = _scope()
    _listed(s, OLD)
    s.receive_files((OWN,))
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened “B.pdf”.)",)


def test_several_own_files_keep_the_files_you_sent_wording():
    s = _scope()
    s.receive_files((OWN, OLD[0]))
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened any of the 2 files you sent.)",)
    assert s.admit(K.STORED, "x").note == (
        "(Alex wrote this without opening any of the 2 files you sent.)")


# --- a turn with no file of its own (T3, T6, Astra d1) -------------------------------------------

def test_a_listed_turn_that_handed_off_any_listed_file_carries_no_line():
    s = _scope()
    _listed(s, OLD[:3])
    s.note_handed_off(OLD[1][0])
    assert s.admit(K.FINAL_REPLY, "x").annotations == ()


def test_a_listed_turn_that_acted_on_nothing_counts_the_files_it_listed():
    s = _scope()
    _listed(s, OLD[:3])
    a = s.admit(K.FINAL_REPLY, "x")
    assert a.annotations == ("(Alex hasn't opened any of the 3 files Alex listed.)",)
    assert s.admit(K.STORED, "x").note == (
        "(Alex wrote this without opening any of the 3 files Alex listed.)")


@pytest.mark.parametrize("arming", ["listed", "tried", "mixed"])
def test_a_turn_with_no_file_of_its_own_never_says_you_sent_in_this_turn(arming):
    s = _scope()
    if arming in ("listed", "mixed"):
        _listed(s, OLD[:2])
    if arming in ("tried", "mixed"):
        for path, name in OLD[2:4]:
            s.note_read_attempt(path, display_name=name)
            s.note_read_failed(path)
    want = {"listed": "any of the 2 files Alex listed",
            "tried": "any of the 2 files Alex tried to open",
            "mixed": "any of the 4 files Alex listed or tried to open"}[arming]
    # every admission kind (Terra, diff round 1): the line is THERE, with the
    # truthful wording, and never the own-files phrase
    for kind in (K.FINAL_REPLY, K.STREAM_UPDATE, K.DISCRETE, K.CAPTION, K.KEYBOARD,
                 K.STORED):
        a = s.admit(kind, "x")
        assert all(SENT not in line for line in a.annotations), (kind, a.annotations)
        assert SENT not in str(a) and SENT not in (a.note or "")
        if kind is K.STORED:
            assert want in (a.note or ""), (kind, a.note)
        else:
            assert any(want in line for line in a.annotations), (kind, a.annotations)
            assert want in str(a), kind


def _fail_reads(s, files):
    for path, name in files:
        s.note_read_attempt(path, display_name=name)
        s.note_read_failed(path)


@pytest.mark.parametrize("kind", [K.FINAL_REPLY, K.STREAM_UPDATE, K.DISCRETE, K.CAPTION,
                                  K.KEYBOARD, K.STORED], ids=lambda k: k.name)
@pytest.mark.parametrize("arming,qualifier", [("listed", "listed"),
                                              ("tried", "tried to open"),
                                              ("mixed", "listed or tried to open")])
def test_non_own_count_line_names_the_persona(arming, qualifier, kind):
    """#1247: Casa knows no persona's pronouns, so a count of several files that
    were not the turn's own names the agent by the line's own persona label —
    never "it" — live and STORED alike. Specified by astra in the red-case
    round; at 9636f81d every arm said "files it …"."""
    s = _scope("Ellen")
    if arming == "listed":
        _listed(s, OLD[:2])
    elif arming == "tried":
        _fail_reads(s, OLD[:2])
    else:
        _listed(s, OLD[:1])
        _fail_reads(s, OLD[1:2])
    if kind is K.STORED:
        line = f"(Ellen wrote this without opening any of the 2 files Ellen {qualifier}.)"
    else:
        line = f"(Ellen hasn't opened any of the 2 files Ellen {qualifier}.)"
    a = s.admit(kind, "x")
    assert a.annotations == (line,)
    if kind is K.STORED:
        assert a.note == line
        assert str(a) == "x"
    else:
        assert str(a) == line + "\n\nx"


def test_a_failed_read_of_an_unlisted_path_is_counted_as_tried_not_listed():
    s = _scope()
    _listed(s, OLD[:1])
    s.note_read_attempt(OLD[5][0], display_name="old-5.pdf")
    s.note_read_failed(OLD[5][0])
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened any of the 2 files Alex listed or tried to open.)",)
    assert s.admit(K.STORED, "x").note == (
        "(Alex wrote this without opening any of the 2 files Alex listed or tried to open.)")


def test_two_failed_reads_with_no_listing_are_files_it_tried_to_open():
    s = _scope()
    for path, name in OLD[:2]:
        s.note_read_attempt(path, display_name=name)
        s.note_read_failed(path)
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened any of the 2 files Alex tried to open.)",)


def test_a_read_attempt_on_a_listed_path_keeps_it_listed():
    s = _scope()
    _listed(s, OLD[:2])
    s.note_read_attempt(OLD[0][0], display_name="old-0.pdf")
    s.note_read_failed(OLD[0][0])
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened any of the 2 files Alex listed.)",)


# --- the hand-off tool records evidence only on success (T4) -------------------------------------

class _Sched:
    def add_job(self, *a, **k):
        pass


PDF = b"%PDF-1.4\n%%EOF\n"


@pytest.fixture
async def inbox(tmp_path):
    await ai.wire(_Sched(), str(tmp_path / "agent-inbox"), role="assistant")
    yield ai.get_inbox("assistant")
    ai._reset_for_tests()


@pytest.fixture
async def handoff(tmp_path):
    await ph.wire(_Sched(), str(tmp_path / "handoff"))
    return ph.root()


async def _call(tool, args, scope):
    token = agent_mod.origin_var.set({"role": "assistant", "turn_scope": scope})
    try:
        out = await tool.handler(args)
    finally:
        agent_mod.origin_var.reset(token)
    return out["content"][0]["text"]


async def test_listing_then_sharing_a_file_discharges_the_line(inbox, handoff):
    await inbox.publish(PDF, ".pdf", "a.pdf")
    await inbox.publish(PDF, ".pdf", "b.pdf")
    s = _scope()
    await _call(tools.list_inbound_files, {}, s)
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened any of the 2 files Alex listed.)",)
    f = inbox.list_files()[0]
    text = await _call(tools.share_inbound_file, {"path": f.path}, s)
    assert text.startswith("Shared ")
    assert s.admit(K.FINAL_REPLY, "x").annotations == ()


async def test_a_refused_or_failed_share_records_no_hand_off(inbox, handoff, monkeypatch):
    await inbox.publish(PDF, ".pdf", "a.pdf")
    [f] = inbox.list_files()
    s = _scope()
    await _call(tools.list_inbound_files, {}, s)
    await _call(tools.share_inbound_file, {"path": f.path + ".nope"}, s)   # not an inbound file
    assert s.evidence.handed_off == set()

    def boom(*a, **k):
        raise casa_handoff.HandoffError("storage_failed", "disk full")
    monkeypatch.setattr(casa_handoff, "publish", boom)
    text = await _call(tools.share_inbound_file, {"path": f.path}, s)
    assert "could not be shared" in text
    assert s.evidence.handed_off == set()
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened “a.pdf”.)",)


async def test_sharing_a_file_marks_that_file_as_handed_on_and_no_other(inbox, handoff):
    """#1829: the mark is what lets a full inbox drop the file. It goes on the
    file that was copied, by Casa's own name for it — here the second file's
    display name is the first file's Casa name."""
    first = (await inbox.publish(PDF, ".pdf", "a.pdf")).name
    second = (await inbox.publish(PDF, ".pdf", first)).name
    f = next(x for x in inbox.list_files() if x.name == second)
    text = await _call(tools.share_inbound_file, {"path": f.path}, _scope())
    assert text.startswith("Shared ")
    assert inbox.handed_on(second) and not inbox.handed_on(first)


async def test_a_share_that_did_not_happen_marks_nothing(inbox, handoff, monkeypatch):
    name = (await inbox.publish(PDF, ".pdf", "a.pdf")).name
    [f] = inbox.list_files()
    await _call(tools.share_inbound_file, {"path": f.path + ".nope"}, _scope())

    def boom(*a, **k):
        raise casa_handoff.HandoffError("storage_failed", "disk full")
    monkeypatch.setattr(casa_handoff, "publish", boom)
    await _call(tools.share_inbound_file, {"path": f.path}, _scope())
    assert not inbox.handed_on(name)


async def test_a_mark_that_cannot_be_written_does_not_fail_the_share(
        inbox, handoff, monkeypatch):
    await inbox.publish(PDF, ".pdf", "a.pdf")
    [f] = inbox.list_files()

    def boom(name):
        raise OSError(28, "no space")
    monkeypatch.setattr(inbox, "mark_handed_on", boom)
    text = await _call(tools.share_inbound_file, {"path": f.path}, _scope())
    assert text.startswith("Shared ")


async def test_a_share_with_no_handoff_folder_records_no_hand_off(inbox, monkeypatch):
    await inbox.publish(PDF, ".pdf", "a.pdf")
    [f] = inbox.list_files()
    monkeypatch.setattr(ph, "root", lambda: None)
    s = _scope()
    await _call(tools.list_inbound_files, {}, s)
    await _call(tools.share_inbound_file, {"path": f.path}, s)
    assert s.evidence.handed_off == set()


async def test_a_document_without_a_display_name_is_not_listed_as_a_photo(inbox):
    await inbox.publish(PDF, ".pdf", "")
    text = await _call(tools.list_inbound_files, {}, _scope())
    assert "a photo" not in text
    assert "1. a file — PDF" in text


# --- a file Read cannot open is never named or counted ------------------------------------------
# No read can clear the line for a Word, Excel or PowerPoint file, so the line
# leaves it out; the obligation itself is armed as before.

@pytest.mark.parametrize("ext", [".docx", ".xlsx", ".pptx"])
async def test_a_listing_of_only_a_file_read_cannot_open_carries_no_line(inbox, ext):
    from test_agent_inbox import OFFICE
    await inbox.publish(OFFICE, ext, "notes" + ext)
    s = _scope()
    await _call(tools.list_inbound_files, {}, s)
    a = s.admit(K.FINAL_REPLY, "I can't open Word files.")
    assert a.annotations == () and str(a) == "I can't open Word files."
    stored = s.admit(K.STORED, "later")
    assert stored.annotations == () and stored.note == ""


async def test_an_own_unreadable_file_carries_no_line_and_a_listing_does_not_widen_it(inbox):
    from types import SimpleNamespace as NS
    from test_agent_inbox import OFFICE
    own = await inbox.publish(OFFICE, ".xlsx", "budget.xlsx")
    await inbox.publish(PDF, ".pdf", "invoice.pdf")
    path = os.path.join(inbox.ready_dir, own.name)
    msg = NS(id="m", channel="telegram", type=NS(value="channel_in"),
             context={"cid": "c", "_received_file": {
                 "files": [{"path": path, "name": "budget.xlsx"}], "note": "n"}})
    s = ob.TurnScope.mint(msg, NS(role="assistant", character=NS(name="Alex")))
    assert s.admit(K.FINAL_REPLY, "x").annotations == ()
    await _call(tools.list_inbound_files, {}, s)            # shows invoice.pdf too
    assert set(s._read_before_describe().sources.values()) == {"own"}
    assert s.admit(K.FINAL_REPLY, "x").annotations == ()
    assert s.admit(K.STORED, "x").note == ""


async def test_a_listing_of_readable_and_unreadable_files_names_only_the_readable(inbox):
    from test_agent_inbox import OFFICE
    await inbox.publish(PDF, ".pdf", "a.pdf")
    await inbox.publish(OFFICE, ".docx", "notes.docx")
    s = _scope()
    await _call(tools.list_inbound_files, {}, s)
    assert s.admit(K.FINAL_REPLY, "x").annotations == ("(Alex hasn't opened “a.pdf”.)",)
    assert s.admit(K.STORED, "x").note == "(Alex wrote this without opening “a.pdf”.)"
    await inbox.publish(PDF, ".pdf", "b.pdf")
    s = _scope()
    await _call(tools.list_inbound_files, {}, s)
    assert s.admit(K.FINAL_REPLY, "x").annotations == (
        "(Alex hasn't opened any of the 2 files Alex listed.)",)
    assert s.admit(K.STORED, "x").note == (
        "(Alex wrote this without opening any of the 2 files Alex listed.)")
