"""Card model, rendering and fallbacks for operator approval cards."""

import json

import approval_card
from approval_card import (
    Card, CardLine, card_from_reply, fit_lead, fit_lines, render_card, shift_entities,
    text_fallback, tool_fallback,
)
from text_util import utf16_len


def display_utf16_index_of(display, s):
    return utf16_len(display[:display.index(s)])


def test_layout_matches_the_approved_card():
    card = Card(title="🔐 Allow Ellen to send an email to Marco?", summary="Sends the invoice.",
                lines=(CardLine("To", "marco@example.com"), CardLine("Hidden copy", "a@b.c", True)))
    display, ents = render_card(card)
    assert display == ("🔐 Allow Ellen to send an email to Marco?\n\nSends the invoice.\n\n"
                       "To: marco@example.com\n⚠️ Hidden copy: a@b.c")
    assert [(e.type, e.offset, e.length) for e in ents] == [
        ("bold", 0, utf16_len("🔐 Allow Ellen to send an email to Marco?")),
        ("bold", display_utf16_index_of(display, "To:"), 3),
        ("bold", display_utf16_index_of(display, "Hidden copy:"), 12)]


def test_field_content_never_shapes_an_entity():
    nasty = "[Invoice](https://evil.example) **urgent** `x` 😀"
    title = f"🔐 Allow Ellen to {nasty}?"
    label = "**L** [a](https://b.c)"
    card = Card(title=title, summary=nasty, lines=(CardLine(label, nasty),))
    display, ents = render_card(card)
    assert display == f"{title}\n\n{nasty}\n\n{label}: {nasty}"          # the whole text, literal
    spans = [(e.type, e.offset, e.length) for e in ents]
    assert spans == [("bold", 0, utf16_len(title)),
                     ("bold", utf16_len(f"{title}\n\n{nasty}\n\n"), utf16_len(label) + 1)]
    decoded = [display.encode("utf-16-le")[2 * o: 2 * (o + n)].decode("utf-16-le") for _, o, n in spans]
    assert decoded == [title, label + ":"]


def test_reply_bounds_are_checked_in_utf16_and_never_clipped():
    ok = json.dumps({"action": "a" * 80, "summary": "s", "lines": []})
    assert card_from_reply(ok, who="Ellen") is not None
    assert card_from_reply(json.dumps({"action": "😀" * 41, "summary": "s", "lines": []}), who="Ellen") is None  # 82 units
    for bad in ({"action": "x", "summary": "s" * 241, "lines": []},
                {"action": "x", "summary": "s", "lines": [{"label": "l", "value": "v"}] * 6},
                {"action": "x", "summary": "a\nb", "lines": []},
                {"action": "x‮", "summary": "s", "lines": []}):
        assert card_from_reply(json.dumps(bad), who="Ellen") is None
    assert card_from_reply("not json", who="Ellen") is None


def test_reply_builds_the_title_from_who_and_action_unless_given():
    reply = json.dumps({"action": "send an email to Marco", "summary": "s", "lines": []})
    assert card_from_reply(reply, who="Ellen").title == "🔐 Allow Ellen to send an email to Marco?"
    assert card_from_reply(reply, who="Ellen", title="🔐 Erase?").title == "🔐 Erase?"


def test_a_model_card_keeps_its_action_and_a_fallback_has_none():
    reply = json.dumps({"action": "send an email to Marco", "summary": "s", "lines": []})
    assert card_from_reply(reply, who="Ellen").action == "send an email to Marco"
    assert card_from_reply(reply, who="Ellen", title="🔐 Erase?").action == "send an email to Marco"
    assert tool_fallback(who="Ellen", plugin="gmail", args={"to": "a@b.c"}).action == ""
    assert text_fallback("🔐 Install?\nbody").action == ""


def test_reply_line_bounds_and_shape_are_checked():
    def line(**kw):
        return json.dumps({"action": "x", "summary": "s", "lines": [kw]})
    assert card_from_reply(line(label="l" * 32, value="v" * 600), who="E") is not None
    assert card_from_reply(line(label="l" * 33, value="v"), who="E") is None
    assert card_from_reply(line(label="l", value="v" * 601), who="E") is None
    assert card_from_reply(line(label="l", value="a\nb"), who="E") is None
    assert card_from_reply(line(label="l", value=3), who="E") is None
    assert card_from_reply(json.dumps(["x"]), who="E") is None
    assert card_from_reply(json.dumps({"action": "x", "summary": "s"}), who="E") is None


def test_only_the_first_two_sensitive_lines_are_flagged():
    def flags(*marks):
        reply = json.dumps({"action": "x", "summary": "s", "lines": [
            {"label": str(i), "value": "v", "sensitive": m} for i, m in enumerate(marks)]})
        return [l.sensitive for l in card_from_reply(reply, who="Ellen").lines]
    assert flags(True, True) == [True, True]
    assert flags(True, True, True) == [True, True, False]
    assert flags(False, True, False, True, True) == [False, True, False, True, False]


def test_worst_case_model_card_fits():
    # Every field at its bound in astral characters (two units each), two
    # warning marks: title 2 + 7 + 128 + 4 + 80 + 1 = 222, summary 2 + 240,
    # line separators 2 + 4, marks 2 * 3, labels 5 * (32 + 2), values 5 * 600.
    who = "😀" * 64                                 # display names are capped at 64 code points
    reply = {"action": "😀" * 40, "summary": "😀" * 120,
             "lines": [{"label": "😀" * 16, "value": "😀" * 300, "sensitive": True} for _ in range(5)]}
    display, _ = render_card(card_from_reply(json.dumps(reply), who=who))
    assert utf16_len(display) == 3646
    # Under Telegram's 4,096 with Casa's own note line and what admission prepends.
    assert utf16_len(display) <= 3700


def test_tool_fallback_respects_every_budget():
    # canonical order is recursive sorted keys: "body", the twelve "p…" leaves, then "to"
    huge = {"p" * 350: {f"k{i:02d}": "v" for i in range(12)}, "body": "x" * 5000,
            "to": ["a@b.c", "d@e.f"]}
    card = tool_fallback(who="Ellen", plugin="gmail", args=huge)
    display, _ = render_card(card)
    assert card.title == "🔐 Allow Ellen to use gmail?"
    assert utf16_len(display) <= 2600
    assert all(utf16_len(l.label) <= 40 for l in card.lines)
    assert card.lines[0].value.endswith("(5000 characters)")
    assert len(card.lines) == 13 and card.lines[-1].value == "…and 2 more"


def test_tool_fallback_of_a_call_without_arguments_shows_the_plugins_description():
    card = tool_fallback(who="Ellen", plugin="gmail", args={},
                         summary="Revokes Gmail's access at Google.\nReconnecting needs a new sign-in.")
    display, ents = render_card(card)
    assert display == ("🔐 Allow Ellen to use gmail?\n\n"
                       "Revokes Gmail's access at Google. Reconnecting needs a new sign-in.")
    assert len(ents) == 1                               # the title only: the text stays literal
    # Without a description the empty call is shown as before; with arguments
    # the description is shown above them (#1788).
    assert render_card(tool_fallback(who="E", plugin="p", args={}))[0].endswith("\n\n{}")
    assert tool_fallback(who="E", plugin="p", args={"a": 1}, summary="S").summary == "S"


def test_tool_fallback_description_is_literal_and_within_budget():
    card = tool_fallback(who="E", plugin="p" * 2500, args={}, summary="**x‮**" + "y" * 900)
    display, _ = render_card(card)
    assert utf16_len(display) <= 2600
    assert card.summary.startswith("**x\\u202e**") and card.summary.endswith("…")
    assert utf16_len(tool_fallback(who="E", plugin="p", args={}, summary="y" * 900).summary) == 400


def test_tool_fallback_quotes_a_scalar_list():
    card = tool_fallback(who="Ellen", plugin="gmail", args={"to": ["a@b.c", "d@e.f"]})
    assert [(l.label, l.value) for l in card.lines] == [("To", '["a@b.c", "d@e.f"]')]


def test_a_written_line_has_room_for_every_recipient_of_an_ordinary_send():
    # #1800: five ordinary addresses on one line are over 160 units; that bound
    # refused the card that named them all, and Casa's own card then cut the
    # list after three.
    to = ", ".join(f"{name}.studio-rossi@example.com" for name in
                   ("anna.devries", "bram.jansen", "carla.rossi", "daan.smit", "eva.bakker"))
    reply = json.dumps({"action": "email five people", "summary": "s",
                        "lines": [{"label": "To", "value": to}]})
    assert utf16_len(to) > 160
    assert card_from_reply(reply, who="Ellen").lines[0].value == to


GUESTS = [f"guest{i:02d}.studio-rossi@example.com" for i in range(1, 41)]


def test_tool_fallback_shows_a_list_of_addresses_whole():
    # #1800: thirteen addresses were cut to the first three and a character count.
    card = tool_fallback(who="Ellen", plugin="google-calendar", tool="send_invitation",
                         args={"guests": GUESTS[:13]})
    assert card.lines[0].value == json.dumps(GUESTS[:13])


def test_tool_fallback_never_cuts_an_item_and_says_how_many_it_does_not_show():
    card = tool_fallback(who="Ellen", plugin="google-calendar", tool="send_invitation",
                         args={"guests": GUESTS})
    value = card.lines[0].value
    shown, closing = value.rsplit("] and ", 1)
    kept = json.loads(shown + "]")
    assert kept == GUESTS[:len(kept)] and 13 < len(kept) < 40
    assert closing == f"{40 - len(kept)} of 40 not shown"
    assert utf16_len(value) <= 600
    # one more item would not have fitted
    assert utf16_len(json.dumps(GUESTS[:len(kept) + 1])) + utf16_len(
        " and 40 of 40 not shown") > 600


def test_tool_fallback_counts_the_items_of_a_list_whose_first_item_does_not_fit():
    card = tool_fallback(who="E", plugin="p", args={"notes": ["n" * 700, "b", "c"]})
    assert card.lines[0].value == '["' + "n" * 118 + "… (714 characters, 3 items)"


def test_tool_fallback_escapes_each_item_of_a_long_list():
    # The first item is the one shown: JSON escapes its line break, Casa its
    # direction mark.
    items = ["a\nb\u202ec" + "x" * 300, "y" * 300, "z" * 300]
    value = tool_fallback(who="E", plugin="p", args={"k": items}).lines[0].value
    assert value.startswith('["a\\nb\\u202ec')
    assert "\n" not in value and "\u202e" not in value
    assert value.endswith("] and 2 of 3 not shown")


def test_fit_lines_keeps_a_text_within_the_limit_unchanged():
    text = "🔐 Install x?\nMission: y\n\nDigests:\nroot"
    assert fit_lines(text, utf16_len(text)) == text


def test_fit_lines_keeps_whole_leading_lines_and_says_how_many_it_left_out():
    text = "\n".join(["🔐 Install x?"] + [f"line {i:02d} " + "x" * 40 for i in range(100)])
    fitted = fit_lines(text, 1000)
    assert utf16_len(fitted) <= 1000
    *kept, closing = fitted.split("\n")
    assert kept == text.split("\n")[:len(kept)] and len(kept) > 1
    assert closing == f"…and {101 - len(kept)} more lines"


def test_fit_lines_cuts_a_first_line_that_alone_is_over_the_limit():
    # A component id has no length cap, so an install's title can be longer
    # than the whole card may be; astral characters count two units each.
    text = "🔐 Install " + "😀" * 3000 + "\nMission: y"
    fitted = fit_lines(text, 3900)
    assert utf16_len(fitted) <= 3900
    title, closing = fitted.split("\n")
    assert title.startswith("🔐 Install 😀") and title.endswith("…")
    assert closing == "…and 1 more line"


def test_fit_lines_always_keeps_the_first_line():
    text = "🔐 " + "t" * 50 + "\n" + "x" * 50
    assert fit_lines(text, 75) == "🔐 " + "t" * 50 + "\n…and 1 more line"


def test_tool_fallback_says_how_many_lines_it_left_out():
    card = tool_fallback(who="Ellen", plugin="p", args={f"k{i:02d}": "v" for i in range(20)})
    assert len(card.lines) == 13 and card.lines[-1].value == "…and 8 more"


def test_tool_fallback_labels_nested_paths_and_cuts_long_values():
    card = tool_fallback(who="E", plugin="p", args={"mail_to": {"first_name": "v" * 161}})
    (line,) = card.lines
    assert line.label == "Mail to › First name"
    assert line.value == "v" * 120 + "… (161 characters)"


def test_tool_fallback_escapes_unsafe_values_and_stops_at_the_card_budget():
    card = tool_fallback(who="E", plugin="p", args={"a": "x‮y\n"})
    assert card.lines[0].value == "x\\u202ey\\u000a"
    # a long plugin name eats the card budget before the twelve-line cap
    wide = {f"k{i:02d}" + "x" * 50: "v" * 160 for i in range(12)}
    card = tool_fallback(who="E", plugin="p" * 600, args=wide)
    display, _ = render_card(card)
    assert utf16_len(display) <= 2600
    shown = len(card.lines) - 1
    assert 0 < shown < 12
    assert card.lines[-1].label == "" and card.lines[-1].value == f"…and {12 - shown} more"


def test_lone_surrogates_never_reach_telegram():
    for card in (Card(title="🔐 Allow Ellen to x\ud800?", summary="s\udfff", lines=(CardLine("l\ud800", "v\udc00"),)),
                 tool_fallback(who="Ellen", plugin="p", args={"k": "v\ud800"}),
                 text_fallback("🔐 T\ud800\nbody\udfff")):
        display, ents = render_card(card)
        display.encode("utf-8")                     # raises on a lone surrogate
        for e in ents:
            assert e.offset + e.length <= utf16_len(display)


def test_tool_fallback_survives_deep_nesting():
    deep = cur = {}
    for _ in range(5000):
        cur["n"] = {}; cur = cur["n"]
    cur["leaf"] = "v"
    card = tool_fallback(who="Ellen", plugin="p", args={"a": deep, "b": "x"})
    display, _ = render_card(card)
    assert utf16_len(display) <= 2600 and any(l.value == "…" for l in card.lines)


def test_text_fallback_keeps_the_body_literal_with_a_bold_title():
    body = "🔐 Plugin callback consent\n\nPlugin 'gmail' wants … GET /callback/x"
    display, ents = render_card(text_fallback(body))
    assert display == body and [(e.offset, e.length) for e in ents] == [(0, utf16_len("🔐 Plugin callback consent"))]


def test_shift_entities_moves_every_offset_by_the_prefix():
    _, ents = render_card(Card(title="T"))
    assert shift_entities(ents, "(note 😀)\n\n")[0].offset == utf16_len("(note 😀)\n\n")


def test_the_prompt_keeps_bare_numbers_as_numbers():
    """#1618: one call's x and y were described as "near top-left" on one card
    and "bottom-left" on another; the facts carried no frame for either."""
    import approval_card
    assert "never turn a bare number" in approval_card.SYSTEM_PROMPT


def test_the_prompt_asks_for_every_recipient_by_name():
    """#1800: "group them" let nine recipients become "9 people at
    example.com", and a headline count left a hidden copy out."""
    import approval_card
    prompt = approval_card.SYSTEM_PROMPT
    assert "Recipients are never reduced to a count" in prompt
    assert "say plainly how many more are not shown" in prompt
    assert "Every recipient, amount" not in prompt


# ---- #1788: the fallback names the tool it approves --------------------------

def test_an_argument_called_tool_never_reads_as_the_approved_tool():
    card = tool_fallback(who="Ellen", plugin="gmail", tool="allow_reading_always",
                         args={"tool": "get_message"})
    assert card.title == "🔐 Allow Ellen to use allow_reading_always (gmail)?"
    display, ents = render_card(card)
    assert display.split("\n")[2] == "Tool: get_message"   # a line after the title
    first = ents[0]
    assert (first.type, first.offset, first.length) == ("bold", 0, utf16_len(card.title))


def test_the_summary_is_shown_on_a_call_with_arguments():
    card = tool_fallback(who="E", plugin="p", tool="t", args={"a": 1}, summary="S")
    assert card.summary == "S"
    assert [(l.label, l.value) for l in card.lines] == [("A", "1")]


def test_the_tool_name_in_the_title_is_escaped_and_bounded():
    card = tool_fallback(who="E", plugin="p", tool="x\u202ey" + "z" * 200, args={"a": 1})
    assert "\u202e" not in card.title
    prefix, suffix = "🔐 Allow E to use ", " (p)?"
    assert card.title.startswith(prefix) and card.title.endswith(suffix)
    shown = card.title[len(prefix):-len(suffix)]
    assert shown.startswith("x\\u202ey") and shown.endswith("…")
    assert utf16_len(shown) <= 64


# ---- #1790: declared order, list boundaries, JSON-looking strings -------------

_FULL_CALL = {
    "action": "move", "calendarId": "primary", "eventId": "e1", "guests": ["a@b.c"],
    "guests_after": ["a@b.c", "d@e.f"], "marker": "m", "new_end": "2026-12-12T11:00",
    "new_location": "Room 3", "new_start": "2026-12-12T10:00", "new_timezone": "Europe/Rome",
    "new_title": "Board", "quiet": False, "start": "2026-12-11T10:00", "title": "Board review",
    "whole_series": True,
}


def test_declared_order_keeps_what_matters_on_a_full_card():
    order = ["title", "start", "whole_series", "action", "calendarId", "eventId", "guests",
             "guests_after", "new_title", "new_start", "new_end", "new_location",
             "new_timezone", "quiet", "marker"]
    card = tool_fallback(who="E", plugin="calendar", tool="change_meeting",
                         args=_FULL_CALL, order=order)
    labels = [l.label for l in card.lines]
    assert labels[:3] == ["Title", "Start", "Whole series"]
    assert len(card.lines) == 13 and card.lines[-1].value == "…and 3 more"
    assert "Marker" not in labels


def test_names_the_schema_does_not_list_come_last_sorted():
    card = tool_fallback(who="E", plugin="p", tool="t", args={"c": 1, "a": 2, "b": 3},
                         order=["b"])
    assert [l.label for l in card.lines] == ["B", "A", "C"]


def test_nested_keys_keep_their_sorted_order():
    card = tool_fallback(who="E", plugin="p", tool="t", args={"outer": {"z": 1, "a": 2}},
                         order=["outer"])
    assert [l.label for l in card.lines] == ["Outer › A", "Outer › Z"]


def test_list_items_keep_their_boundaries():
    def text(words):
        args = {"criteria": {"containWords": words}, "action": {"addLabelIds": ["STARRED"]},
                "apply_to_existing": True}
        return render_card(tool_fallback(who="E", plugin="gmail", tool="create_filter",
                                         args=args))[0]
    one, two, bare = text(["red, blue"]), text(["red", "blue"]), text("red, blue")
    assert len({one, two, bare}) == 3
    assert 'Criteria › Containwords: ["red, blue"]' in one.split("\n")
    assert 'Criteria › Containwords: ["red", "blue"]' in two.split("\n")
    assert "Criteria › Containwords: red, blue" in bare.split("\n")


def test_a_string_that_reads_as_json_is_quoted():
    def text(args):
        return render_card(tool_fallback(who="E", plugin="calendar", tool="t", args=args))[0]
    keep = text({"eventId": "e1", "change_location": "Room 3", "change_title": None})
    rename = text({"eventId": "e1", "change_location": "Room 3", "change_title": "null"})
    assert keep != rename
    assert "Change title: null" in keep.split("\n")
    assert 'Change title: "null"' in rename.split("\n")
    lines = text({"amount": "10", "n": 10, "s": "Board review"}).split("\n")[2:]
    assert lines == ['Amount: "10"', "N: 10", "S: Board review"]


def test_a_literal_escape_never_reads_as_a_control_character():
    def value(body):
        return tool_fallback(who="E", plugin="gmail", tool="send_message",
                             args={"body": body}).lines[0].value
    newline, literal = value("First\nSecond"), value("First\\u000aSecond")
    assert newline != literal
    assert newline == "First\\u000aSecond"
    # A backslash in front of an escaped code point is kept apart from it too.
    assert value("a\\\nb") != value("a\\\\u000ab")
    # One backslash then a line break, against one literal "\u000a".
    assert value("\\\n") != value("\\u000a")
    # Ordinary backslashes, such as a Windows path, are left as they are.
    assert value("C:\\Users\\ellen") == "C:\\Users\\ellen"


def test_text_nested_past_the_parser_limit_is_shown_as_text():
    """A value whose text is brackets nested too deep for ``json.loads``
    (RecursionError, which Python 3.11 reaches sooner) is an ordinary string."""
    deep = "[" * 100_000 + "]" * 100_000
    card = tool_fallback(who="E", plugin="p", tool="t", args={"body": deep})
    assert card.lines[0].value.startswith("[[[") and card.lines[0].value.endswith(
        "(200000 characters)")


# --- Lead lines: what Casa looked up, shown before the lines the card was written with ------

def _bold_texts(display, ents):
    raw = display.encode("utf-16-le")
    return [raw[2 * e.offset: 2 * (e.offset + e.length)].decode("utf-16-le") for e in ents]


LEADS = (CardLine("Account", "Savings, ING"), CardLine("Bank", "ING Bank N.V."),
         CardLine("Holder", "Lesina Holding"))


def _led(lead=LEADS):
    return Card(title="🔐 Allow Alex to erase one bank account's local history?", summary="Removes it.",
                lead=lead, lines=(CardLine("Erased", "history", True), CardLine("", "note", True)),
                action="erase one bank account's local history")


def test_lead_lines_come_first_under_the_summary():
    card = Card(title="🔐 Allow Alex to erase one bank account's local history?", summary="Removes it.",
                lead=(CardLine("Account", "Savings, ING, NL12 … 3456"),),
                lines=(CardLine("Erased", "history", True), CardLine("", "note", True)))
    text, _ = render_card(card)
    assert text == ("🔐 Allow Alex to erase one bank account's local history?\n\nRemoves it.\n\n"
                    "Account: Savings, ING, NL12 … 3456\n⚠️ Erased: history\n⚠️ note")


def test_a_card_without_lead_lines_renders_as_before():
    card = Card(title="🔐 Allow Ellen to send an email to Marco?", summary="Sends the invoice.",
                lines=(CardLine("To", "marco@example.com"), CardLine("Hidden copy", "a@b.c", True)))
    assert card.lead == ()
    display, ents = render_card(card)
    assert display == ("🔐 Allow Ellen to send an email to Marco?\n\nSends the invoice.\n\n"
                       "To: marco@example.com\n⚠️ Hidden copy: a@b.c")
    assert [(e.type, e.offset, e.length) for e in ents] == [
        ("bold", 0, utf16_len("🔐 Allow Ellen to send an email to Marco?")),
        ("bold", display_utf16_index_of(display, "To:"), 3),
        ("bold", display_utf16_index_of(display, "Hidden copy:"), 12)]


def test_lead_lines_keep_entities_right_in_utf16():
    card = Card(title="🔐 Allow Alex to erase 😀?", summary="Removes it 😀.",
                lead=(CardLine("🏦 Account", "Savings 😀"), CardLine("Bank", "ING")),
                lines=(CardLine("Erased", "history"),))
    display, ents = render_card(card)
    assert _bold_texts(display, ents) == ["🔐 Allow Alex to erase 😀?", "🏦 Account:", "Bank:", "Erased:"]


def test_lead_only_card_has_one_blank_line_before_it():
    card = Card(title="t", summary="summary", lead=(CardLine("Account", "x"),))
    assert render_card(card)[0] == "t\n\nsummary\n\nAccount: x"


def test_fit_lead_returns_the_same_card_when_it_fits():
    card = _led()
    assert fit_lead(card, limit=utf16_len(render_card(card)[0])) is card
    bare = _led(lead=())
    assert fit_lead(bare, limit=1) is bare


def test_fit_lead_drops_the_last_lead_line_first():
    card = _led()
    fitted = fit_lead(card, limit=utf16_len(render_card(card)[0]) - 1)
    assert fitted.lead == LEADS[:2]
    assert (fitted.title, fitted.summary, fitted.lines, fitted.action) == (
        card.title, card.summary, card.lines, card.action)
    only_one = fit_lead(card, limit=utf16_len(render_card(_led(lead=LEADS[:1]))[0]))
    assert only_one.lead == LEADS[:1]


def test_fit_lead_never_cuts_the_card_itself():
    card = _led()
    fitted = fit_lead(card, limit=10)
    assert fitted == _led(lead=())


def test_fit_lead_counts_utf16_units():
    card = _led(lead=LEADS[:2] + (CardLine("Holder", "🏦" * 60),))
    text = render_card(card)[0]
    n = utf16_len(text)
    assert len(text) == n - 60 - 1          # 60 astral values and the title's emoji
    assert fit_lead(card, limit=n) is card
    assert fit_lead(card, limit=n - 1).lead == card.lead[:-1]      # len() would still fit here


def test_fit_lead_counts_what_is_put_in_front():
    card = _led()
    n = utf16_len(render_card(card)[0])
    assert fit_lead(card, limit=n, prefix_units=0) is card
    assert fit_lead(card, limit=n, prefix_units=1).lead == LEADS[:2]


def test_the_ceilings_are_the_agreed_ones():
    import authz_grants
    assert approval_card.LEAD_CARD_MAX == authz_grants._CHALLENGE_MAX_CHARS == 3900
    assert approval_card.TELEGRAM_TEXT_MAX == 4096
