"""Text messages of a Casa bot ask Telegram for no link preview.

Telegram loads the page behind a text message's first link to build the
preview, as soon as the message is sent. The channel builds its bot with
defaults that turn the preview off (``channels.telegram``, pinned by
``tests/test_telegram_reconnect.py``); this file pins what such defaults do in
the real library: each call Casa makes that carries a text (a new message,
an edit, an inline message's edit, a guest query's answer) puts
``link_preview_options`` with ``is_disabled`` in the request.

Runs in a SUBPROCESS: ``tests/conftest.py`` installs a fake ``telegram`` for
the unit session, and the defaults are applied inside the real library. The
bot is built by the library's own builder, as the channel builds it, over an
``httpx.MockTransport`` that records every request.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap

_SCRIPT = textwrap.dedent(
    r"""
    import asyncio, json
    from urllib.parse import parse_qs

    import httpx
    from telegram import (
        InlineQueryResultArticle, InputTextMessageContent, LinkPreviewOptions,
    )
    from telegram.ext import Application, Defaults
    from telegram.request import HTTPXRequest

    WITH_DEFAULTS = __WITH_DEFAULTS__
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("answerGuestQuery"):
            return httpx.Response(200, json={"ok": True, "result": {
                "inline_message_id": "inl-1"}})
        return httpx.Response(200, json={"ok": True, "result": {
            "message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"}}})

    def flat(r):
        return {k: v[0] for k, v in parse_qs(
            r.content.decode("utf-8"), keep_blank_values=True).items()}

    async def main():
        builder = Application.builder().token("1:AA")
        builder.request(HTTPXRequest(
            httpx_kwargs={"transport": httpx.MockTransport(handler)}))
        if WITH_DEFAULTS:
            builder.defaults(Defaults(
                link_preview_options=LinkPreviewOptions(is_disabled=True)))
        bot = builder.build().bot
        text = "see https://example.test/a"
        await bot.send_message(chat_id=42, text=text)
        await bot.edit_message_text(chat_id=42, message_id=7, text=text)
        await bot.edit_message_text(inline_message_id="inl-1", text=text)
        await bot.answer_guest_query("q-1", InlineQueryResultArticle(
            id="r", title="t", input_message_content=InputTextMessageContent(text)))
        got = []
        for r in seen:
            f = flat(r)
            if "result" in f:
                options = json.loads(f["result"])["input_message_content"].get(
                    "link_preview_options")
            else:
                options = json.loads(f["link_preview_options"]) \
                    if "link_preview_options" in f else None
            got.append((r.url.path.rsplit("/", 1)[-1], options))
        print(json.dumps(got))

    asyncio.run(main())
    """
)

_OFF = {"is_disabled": True}


def _run(with_defaults: bool) -> list:
    import json
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT.replace("__WITH_DEFAULTS__", repr(with_defaults))],
        capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return [tuple(pair) for pair in json.loads(done.stdout.strip().splitlines()[-1])]


def test_a_bot_built_with_the_defaults_asks_for_no_preview_on_every_text_call():
    assert _run(True) == [
        ("sendMessage", _OFF),
        ("editMessageText", _OFF),
        ("editMessageText", _OFF),
        ("answerGuestQuery", _OFF),
    ]


def test_without_the_defaults_the_same_calls_leave_the_preview_to_telegram():
    # The red case: what the same four calls send from a bot built with no
    # defaults, which is what the first test would see were they not applied.
    assert _run(False) == [
        ("sendMessage", None),
        ("editMessageText", None),
        ("editMessageText", None),
        ("answerGuestQuery", None),
    ]
