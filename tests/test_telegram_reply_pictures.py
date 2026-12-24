"""A picture in a Telegram rich message, from a host an installed plugin names
(channels/tg_rich.py, plugin_registry.picture_hosts).

The fake bot's ``do_api_request`` stands in for the raw Bot API call; a
refusal is raised the way python-telegram-bot raises it.
"""
from __future__ import annotations

import json
import random
from unittest.mock import MagicMock

import pytest
from markdown_it import MarkdownIt
from telegram import ReplyParameters
from telegram.error import BadRequest

import plugin_registry
from channels import tg_rich
from channels.tg_rich import (
    FORMAT_GUIDE,
    edit_rich,
    loads_media,
    plain_blocks,
    prepare,
    send_rich,
    send_rich_draft,
)
from telegram_channel_double import _mk_channel_with_fake_bot

HOSTS = frozenset({"cards.example.test", "img.example.test"})
CARD = "https://cards.example.test/normal/front/c/3/c329ff2b.jpg?1783943361"
PICTURE = f"![Counterbalance]({CARD})"
AT = "@"


@pytest.fixture
def approved(monkeypatch):
    monkeypatch.setattr(tg_rich, "picture_hosts", lambda: HOSTS)


def _calls(bot) -> list[tuple[str, dict]]:
    return [(c.args[0], c.kwargs["api_kwargs"]) for c in bot.do_api_request.call_args_list]


def _sent(message_id: int = 12345):
    return MagicMock(message_id=message_id)


# ---------------------------------------------------------------------------
# What stays a picture
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    PICTURE,
    f"A card:\n\n{PICTURE}\n\nand text after it.",
    f"inline {PICTURE} in a sentence",
    f"{PICTURE}\n\n![b](https://img.example.test/a_b/c-d~e.png)",
    "![](https://cards.example.test)",
    "![a](https://cards.example.test/)",
    "![a](https://CARDS.example.TEST/x.jpg)",
    "![a b (c) *d*](https://cards.example.test/x.jpg?exact=Fire+%2F%2F+Ice&format=image)",
    f"[{PICTURE}](https://elsewhere.example.test/page)",
    f"- {PICTURE}\n- second",
    f"> {PICTURE}",
])
def test_a_strict_picture_on_a_named_host_stays_a_picture(text):
    prepared = prepare(text, HOSTS)
    assert prepared.count("![") == text.count("![")
    assert "&#33;" not in prepared
    assert not loads_media(prepared, HOSTS)


def test_a_picture_is_copied_as_written():
    text = "![my_card_name](https://cards.example.test/art_crop/a_b.jpg)"
    assert prepare(text, HOSTS) == text


@pytest.mark.parametrize("picture", [
    "![a](https://other.example.test/x.jpg)",                   # another host
    "![a](https://sub.cards.example.test/x.jpg)",               # a sub-domain
    "![a](https://cards.example.test.evil.example/x.jpg)",      # the host as a prefix
    "![a](https://evilcards.example.test/x.jpg)",               # the host as a suffix
    f"![a](https://user{AT}cards.example.test/x.jpg)",           # a user part
    f"![a](https://cards.example.test{AT}evil.example/x.jpg)",
    "![a](https://cards.example.test:8443/x.jpg)",              # a port
    "![a](HTTPS://cards.example.test/x.jpg)",                   # the scheme in upper case
    "![a](http://cards.example.test/x.jpg)",                    # not https
    "![a](//cards.example.test/x.jpg)",
    "![a](https://cards.example.test/x.jpg#frag)",              # a fragment
    '![a](https://cards.example.test/x.jpg "title")',           # a title
    "![a](<https://cards.example.test/x.jpg>)",                 # angle brackets
    "![a]( https://cards.example.test/x.jpg)",                  # a space
    "![a](https://cards.example.test/x.jpg )",
    "![a](https://cards.example.test/x(1).jpg)",                # a parenthesis
    "![a](https://cards.example.test/x\\.jpg)",                 # a backslash
    "![a](https://cards.example.test\\@evil.example/x.jpg)",
    "![a](https://cards.example.test/x\n.jpg)",                 # a line break
    "![a](https://cards.example.test/a%.jpg)",                  # a lone percent sign
    "![a](https://cards.example.test/a?x=%2)",
    "![a](https://cards.example.test/a?x=%zz)",
    "![a](https://cards.example.test/a;b)",
    "![a](https://cards.example.test/a?b#c)",
    "![a](https://cards.example.test/a?b?c)",
    "![a](https://cards.example.test/a!b)",
    "![a](https://cards.example.test/é.jpg)",                   # not ASCII
    "![a](https://cards.example。test/x.jpg)",
    "![a][ref]\n\n[ref]: https://cards.example.test/x.jpg",     # the reference form
    "![a]\n\n[a]: https://cards.example.test/x.jpg",
    "![a[b]](https://cards.example.test/x.jpg)",                # a bracket in the text
    "![a[b](https://cards.example.test/x.jpg)",
    "![a\\](https://cards.example.test/x.jpg)",
    "![a&amp;b](https://cards.example.test/x.jpg)",
    "![a<b>](https://cards.example.test/x.jpg)",
    "![a`b](https://cards.example.test/x.jpg)",
    "![a\nb](https://cards.example.test/x.jpg)",
    "![a\x85b](https://cards.example.test/x.jpg)",              # a control character
    "![a\x7fb](https://cards.example.test/x.jpg)",
    "![a\u2028b](https://cards.example.test/x.jpg)",
    "![" + "a" * 201 + "](https://cards.example.test/x.jpg)",   # the text too long
    "![a](https://cards.example.test/" + "a" * 490 + ")",       # the address too long
    "![a] (https://cards.example.test/x.jpg)",
    "! [a](https://cards.example.test/x.jpg)",
])
def test_anything_but_the_strict_form_on_a_named_host_shows_as_text(picture):
    prepared = prepare(f"before {picture} after", HOSTS)
    assert "![" not in prepared
    assert not loads_media(prepared, HOSTS)


def test_the_longest_address_allowed_is_512_characters():
    base = "https://cards.example.test/"
    fits = f"![a]({base}{'a' * (512 - len(base))})"
    assert prepare(fits, HOSTS) == fits
    over = f"![a]({base}{'a' * (513 - len(base))})"
    assert "![" not in prepare(over, HOSTS)


def test_with_no_host_named_every_picture_shows_as_text():
    assert prepare(PICTURE) == "&#33;" + PICTURE[1:]
    assert prepare(PICTURE, frozenset()) == "&#33;" + PICTURE[1:]
    assert loads_media(PICTURE)
    assert loads_media(PICTURE, frozenset())


def test_an_escaped_bang_before_a_link_is_no_picture():
    prepared = prepare(f"\\{PICTURE}", HOSTS)
    assert prepared == "&#33;" + PICTURE[1:]
    assert not loads_media(prepared, HOSTS)


def test_a_picture_written_as_a_link_keeps_its_text_and_address():
    assert prepare(f"see {PICTURE} now", HOSTS, as_links=True) == \
        f"see [Counterbalance]({CARD}) now"
    # The link's text is encoded as any link text is.
    assert prepare("![a_b](https://cards.example.test/a_b.jpg)", HOSTS, as_links=True) == \
        "[a&#95;b](https://cards.example.test/a_b.jpg)"


@pytest.mark.parametrize("text", [
    f"{PICTURE} and ![x](https://other.example.test/y.png)",
    # Stretches copied as written: a bare address, a tag's attribute, a link's target.
    f"https://other.example.test/p{PICTURE}",
    f'<a href="{PICTURE}">t</a>',
    f"[t](https://other.example.test/{PICTURE})",
])
def test_as_links_leaves_no_image_syntax_outside_code(text):
    assert "![" not in prepare(text, HOSTS, as_links=True)


# ---------------------------------------------------------------------------
# The floor: what the Markdown may still hold
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("prepared, media", [
    (PICTURE, False),
    (f"text {PICTURE} text {PICTURE}", False),
    (f"!{PICTURE}", False),
    (f"{PICTURE}[", False),
    ("![a](https://other.example.test/x.jpg)", True),
    (f"{PICTURE} ![a](https://other.example.test/x.jpg)", True),
    (f"{PICTURE} ![", True),
    (f'{PICTURE} <img src="https://cards.example.test/x.jpg">', True),
    (f"{PICTURE} <video src=x>", True),
    ("no picture at all", False),
])
def test_the_floor_admits_only_strict_pictures_on_named_hosts(prepared, media):
    assert loads_media(prepared, HOSTS) is media


@pytest.mark.parametrize("text, as_markdown", [
    (f"Run it:\n\n\t{PICTURE}", True),                 # Telegram reads this line as text
    (f"```\ncode\n    ```\n{PICTURE}\n```", True),
    ("Run it:\n\n\t![a](https://other.example.test/i.png?d=1)", False),
    (f'The tag is `<img src="{CARD}">`.', False),
])
async def test_a_picture_inside_code_passes_only_when_strict_and_named(
        approved, text, as_markdown):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.return_value = _sent()
    await send_rich(bot, 100, text)
    ((_endpoint, sent),) = _calls(bot)
    if as_markdown:
        assert sent["rich_message"] == {"markdown": prepare(text, HOSTS)}
    else:
        assert sent["rich_message"] == {"blocks": plain_blocks(text)}


# The pieces a generated text is made of: strict pictures on named and other
# hosts, near misses, and the syntax a picture can sit next to or inside.
_PIECES = [
    PICTURE, "![b](https://img.example.test/p_q.png?a=1&b=%2F)", "![](https://cards.example.test)",
    "![a](https://other.example.test/x.jpg)", "![a](https://cards.example.test.evil.example/x)",
    "![a](https://cards.example.test/a%.jpg)", "![a][r]", "[r]: https://other.example.test/d.jpg",
    "[r]: https://cards.example.test/d.jpg", "![", "!", "[", "]", "(", ")", "](", "\\", "`", "``",
    "```", "\n", "\n\n", "\t", "    ", "> ", "- ", "1. ", "# ", "*", "_", "~~", "|", "| a | b |",
    "|---|---|", "<details><summary>s</summary>", "</details>", "<b>", "</b>", "<aside>",
    "</aside>", "<img src=\"https://other.example.test/i.png\">", "<video src=x>", "<!--", "-->",
    "&#33;", "&excl;", "&amp;", "&lt;", "https://other.example.test/u", "[t](https://other.example.test/l)",
    "<https://other.example.test/a>", "text", " ", "é", "\r\n", "!![", "\\!", "[^1]", "[^1]: note",
]


def _generated(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)
    return ["".join(rng.choice(_PIECES) for _ in range(rng.randint(1, 14)))
            for _ in range(count)]


# A CommonMark reader of its own, with GitHub's tables, as Telegram reads them.
_READER = MarkdownIt("commonmark").enable("table")


def _strict_addresses(markdown: str) -> list[str]:
    return [m.group(1) for m in tg_rich._PICTURE.finditer(markdown)]


def test_every_image_in_outgoing_markdown_is_a_strict_picture_on_a_named_host(approved):
    """The rule itself, over generated texts: in a Markdown payload every
    ``![`` begins a strict picture on a named host, and every image the
    CommonMark reader finds has exactly an address written in one; a draft,
    and a message built without pictures, hold no ``![`` at all."""
    markdown_payloads = pictures_kept = 0
    for text in _generated(20261223, 6000):
        message = tg_rich._message(text)
        if "markdown" in message:
            markdown_payloads += 1
            md = message["markdown"]
            for m in tg_rich._IMAGE_OPEN_RE.finditer(md):
                picture = tg_rich._PICTURE.match(md, m.start())
                assert picture and picture.group(2).lower() in HOSTS, (text, md)
                pictures_kept += 1
            written = set(_strict_addresses(md))
            for token in _READER.parse(md):
                for child in token.children or ():
                    if child.type == "image":
                        assert child.attrs["src"] in written, (text, md)
            assert not tg_rich._MEDIA_TAG.search(md), (text, md)
        for other in (tg_rich._message(text, draft=True),
                      tg_rich._message(text, pictures=False)):
            assert "![" not in other.get("markdown", ""), text
    assert markdown_payloads > 1000 and pictures_kept > 500


# ---------------------------------------------------------------------------
# Sending, editing, drafting
# ---------------------------------------------------------------------------

async def test_a_reply_with_a_picture_goes_out_as_markdown_with_it(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.return_value = _sent()
    text = f"The card:\n\n{PICTURE}"
    await send_rich(bot, 100, text)
    ((endpoint, sent),) = _calls(bot)
    assert endpoint == "sendRichMessage"
    assert sent["rich_message"] == {"markdown": text}


async def test_an_edit_with_a_picture_goes_out_as_markdown_with_it(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.return_value = _sent()
    await edit_rich(bot, PICTURE, chat_id=100, message_id=7)
    ((endpoint, sent),) = _calls(bot)
    assert endpoint == "editMessageText"
    assert sent["rich_message"] == {"markdown": PICTURE}


async def test_a_draft_shows_the_picture_as_a_link(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    await send_rich_draft(bot, 100, 7, f"The card: {PICTURE}", can_stop=True,
                          keep_on_stop=False)
    ((endpoint, sent),) = _calls(bot)
    assert endpoint == "sendRichMessageDraft"
    assert sent["rich_message"] == {"markdown": f"The card: [Counterbalance]({CARD})"}


async def test_a_draft_whose_code_holds_a_named_picture_is_sent_as_plain_blocks(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    text = f"Run it:\n\n\t{PICTURE}"
    await send_rich_draft(bot, 100, 7, text, can_stop=True, keep_on_stop=False)
    ((_endpoint, sent),) = _calls(bot)
    assert sent["rich_message"] == {"blocks": plain_blocks(text)}


async def test_a_refused_picture_message_is_sent_again_with_links(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    text = f"The card:\n\n{PICTURE}\n\nafter"
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_photo_no_media_found"), _sent()]
    recorded = []
    got = await send_rich(bot, 100, text, record=recorded.append)
    (_e1, first), (e2, second) = _calls(bot)
    assert first["rich_message"] == {"markdown": text}
    assert e2 == "sendRichMessage"
    assert second["rich_message"] == {
        "markdown": f"The card:\n\n[Counterbalance]({CARD})\n\nafter"}
    assert len(got) == len(recorded) == 1


async def test_a_refusal_of_the_links_too_ends_in_plain_blocks(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    text = f"The card:\n\n{PICTURE}"
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_photo_no_media_found"), BadRequest("Something else"), _sent()]
    await send_rich(bot, 100, text)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert ["markdown" in p for p in payloads] == [True, True, False]
    assert "![" not in payloads[1]["markdown"]
    assert payloads[2] == {"blocks": plain_blocks(text)}


async def test_a_size_refusal_of_the_links_halves_the_text_and_keeps_the_links(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    text = f"{PICTURE}\n\n{PICTURE}"
    link = f"[Counterbalance]({CARD})"
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_photo_no_media_found"),
        BadRequest("Rich_message_blocks_too_many"), _sent(1), _sent(2)]
    recorded = []
    await send_rich(bot, 100, text, record=recorded.append)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert payloads == [
        {"markdown": text},
        {"markdown": f"{link}\n\n{link}"},
        {"markdown": link},
        {"markdown": link},
    ]
    assert len(recorded) == 2


async def test_plain_blocks_of_the_resend_refused_for_size_are_halved_with_links(approved):
    """A picture in what markdown-it reads as code makes the resend with
    links plain blocks; refused for its size, a new message is halved as any
    plain-blocks message is, and no half holds a picture."""
    _ch, bot = _mk_channel_with_fake_bot()
    text = f"{PICTURE}\n\n\t{PICTURE}"
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_photo_no_media_found"),
        BadRequest("Rich_message_blocks_too_many"), _sent(1), _sent(2)]
    await send_rich(bot, 100, text)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert payloads[0] == {"markdown": text} and "blocks" in payloads[1]
    assert payloads[2] == {"markdown": f"[Counterbalance]({CARD})"}
    assert "blocks" in payloads[3] and len(payloads) == 4


async def test_a_refused_quote_is_dropped_before_the_pictures_are(approved):
    """A refused message with a quote goes again without the quote first, its
    pictures kept; only a refusal of that writes the pictures as links."""
    _ch, bot = _mk_channel_with_fake_bot()
    quote = ReplyParameters(message_id=7, quote="said")
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_photo_no_media_found"),
        BadRequest("Rich_message_photo_no_media_found"), _sent()]
    await send_rich(bot, 100, PICTURE, reply_parameters=quote)
    sent = [(kw["rich_message"], (kw.get("reply_parameters") or {}).get("quote"))
            for _e, kw in _calls(bot)]
    assert sent == [
        ({"markdown": PICTURE}, "said"),
        ({"markdown": PICTURE}, None),
        ({"markdown": f"[Counterbalance]({CARD})"}, "said"),
    ]


async def test_a_reference_image_in_a_text_cut_in_two_is_read_in_its_inline_form(approved):
    """A reference image is no picture as written; a text refused for its
    size has its references written inline before it is cut, and the image
    is then a picture when strict and on a named host."""
    text = "![map][a]\n\nsecond paragraph\n\n[a]: https://cards.example.test/a"
    assert "![" not in prepare(text, HOSTS)
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.side_effect = [BadRequest("Rich_message_too_large"), _sent(1), _sent(2)]
    await send_rich(bot, 100, text)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert payloads[1] == {
        "markdown": "![map](https://cards.example.test/a)\n\nsecond paragraph"}
    assert "![" not in payloads[2]["markdown"]


async def test_a_message_without_a_picture_is_not_sent_twice_as_markdown(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    text = "no picture here\n\nsecond paragraph"
    bot.do_api_request.side_effect = [BadRequest("Something else"), _sent()]
    await send_rich(bot, 100, text)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert ["markdown" in p for p in payloads] == [True, False]


async def test_a_size_refusal_of_a_picture_message_halves_it(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    text = f"{PICTURE}\n\nsecond paragraph"
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_too_large"), _sent(1), _sent(2)]
    await send_rich(bot, 100, text)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert payloads[1:] == [{"markdown": PICTURE}, {"markdown": "second paragraph"}]


async def test_a_size_refusal_of_a_one_paragraph_picture_message_goes_as_plain_blocks(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.side_effect = [BadRequest("Rich_message_too_large"), _sent()]
    await send_rich(bot, 100, PICTURE)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert payloads[1] == {"blocks": plain_blocks(PICTURE)}


async def test_a_refused_picture_edit_is_made_again_with_links(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_photo_no_media_found"), _sent()]
    await edit_rich(bot, PICTURE, chat_id=100, message_id=7)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert payloads == [{"markdown": PICTURE}, {"markdown": f"[Counterbalance]({CARD})"}]


async def test_a_refused_picture_edit_then_a_refusal_of_the_links_ends_in_plain_blocks(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_photo_no_media_found"), BadRequest("Something else"), _sent()]
    await edit_rich(bot, PICTURE, chat_id=100, message_id=7)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert payloads[2] == {"blocks": plain_blocks(PICTURE)}


@pytest.mark.parametrize("refusal", ["Message can't be edited", "Message to edit not found"])
async def test_a_picture_edit_of_a_message_that_cannot_be_edited_is_tried_once(
        approved, refusal):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.side_effect = BadRequest(refusal)
    with pytest.raises(BadRequest):
        await edit_rich(bot, PICTURE, chat_id=100, message_id=7)
    assert bot.do_api_request.await_count == 1


async def test_the_edit_with_links_of_a_message_that_cannot_be_edited_is_the_last(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.side_effect = [
        BadRequest("Rich_message_photo_no_media_found"), BadRequest("Message can't be edited")]
    with pytest.raises(BadRequest):
        await edit_rich(bot, PICTURE, chat_id=100, message_id=7)
    assert bot.do_api_request.await_count == 2


async def test_a_size_refusal_of_a_picture_edit_goes_as_plain_blocks(approved):
    _ch, bot = _mk_channel_with_fake_bot()
    bot.do_api_request.side_effect = [BadRequest("Rich_message_too_large"), _sent()]
    await edit_rich(bot, PICTURE, chat_id=100, message_id=7)
    payloads = [kw["rich_message"] for _e, kw in _calls(bot)]
    assert payloads[1] == {"blocks": plain_blocks(PICTURE)}


def test_the_formatting_note_says_how_a_picture_is_written():
    assert "![name](address)" in FORMAT_GUIDE
    assert "No media" not in FORMAT_GUIDE


# ---------------------------------------------------------------------------
# The hosts the installed plugins name
# ---------------------------------------------------------------------------

def _install(store, name: str, artifact: str, casa: dict | None) -> dict:
    root = store / name / artifact / ".claude-plugin"
    root.mkdir(parents=True)
    manifest = {"name": name, "version": "1.0.0"}
    if casa is not None:
        manifest["casa"] = casa
    (root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return {"name": name, "artifact_id": artifact, "targets": []}


def _publish(monkeypatch, store, entries: list[dict], generation: int) -> None:
    registry = plugin_registry.RegistryData(raw={}, valid=True, entries=entries)
    monkeypatch.setattr(plugin_registry, "_snapshot", plugin_registry._Snapshot(
        registry=registry, registry_path=store / "registry.json", store_root=store,
        generation=generation,
        validation={(e["name"], e["artifact_id"]): None for e in entries}))


@pytest.fixture
def fresh_hosts(monkeypatch):
    monkeypatch.setattr(plugin_registry, "_picture_hosts", (0, frozenset()))


def test_no_snapshot_published_names_no_host(monkeypatch, fresh_hosts):
    monkeypatch.setattr(plugin_registry, "_snapshot", None)
    assert plugin_registry.picture_hosts() == frozenset()
    assert plugin_registry._snapshot is None


def test_the_hosts_are_the_union_over_every_installed_plugin(
        monkeypatch, tmp_path, fresh_hosts):
    entries = [
        _install(tmp_path, "mtg", "a1", {"pictureHosts": ["cards.example.test"]}),
        _install(tmp_path, "maps", "b1",
                 {"pictureHosts": ["img.example.test", "cards.example.test"]}),
        _install(tmp_path, "plain", "c1", None),
    ]
    _publish(monkeypatch, tmp_path, entries, generation=3)
    assert plugin_registry.picture_hosts() == HOSTS
    assert tg_rich.picture_hosts() == HOSTS


def test_an_invalid_declaration_names_nothing(monkeypatch, tmp_path, fresh_hosts):
    entries = [
        _install(tmp_path, "bad", "a1", {"pictureHosts": ["*.example.test"]}),
        _install(tmp_path, "good", "b1", {"pictureHosts": ["img.example.test"]}),
    ]
    _publish(monkeypatch, tmp_path, entries, generation=3)
    assert plugin_registry.picture_hosts() == frozenset({"img.example.test"})


def test_an_invalid_artifact_names_nothing(monkeypatch, tmp_path, fresh_hosts):
    entry = _install(tmp_path, "mtg", "a1", {"pictureHosts": ["cards.example.test"]})
    registry = plugin_registry.RegistryData(raw={}, valid=True, entries=[entry])
    monkeypatch.setattr(plugin_registry, "_snapshot", plugin_registry._Snapshot(
        registry=registry, registry_path=tmp_path / "registry.json", store_root=tmp_path,
        generation=3, validation={("mtg", "a1"): "artifact_invalid"}))
    assert plugin_registry.picture_hosts() == frozenset()


def test_the_hosts_follow_the_published_snapshot(monkeypatch, tmp_path, fresh_hosts):
    first = [_install(tmp_path, "mtg", "a1", {"pictureHosts": ["cards.example.test"]})]
    _publish(monkeypatch, tmp_path, first, generation=3)
    assert plugin_registry.picture_hosts() == frozenset({"cards.example.test"})
    # The same generation is not read again, even when the store changed.
    (tmp_path / "mtg" / "a1" / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "mtg", "casa": {"pictureHosts": ["img.example.test"]}}),
        encoding="utf-8")
    assert plugin_registry.picture_hosts() == frozenset({"cards.example.test"})
    _publish(monkeypatch, tmp_path, first, generation=4)
    assert plugin_registry.picture_hosts() == frozenset({"img.example.test"})
    _publish(monkeypatch, tmp_path, [], generation=5)
    assert plugin_registry.picture_hosts() == frozenset()
