"""At DEBUG, each Bot API call that posts or edits a message, or answers a tap,
leaves one line naming the bot, the chat, the message id (or the inline message
id) and its buttons' callback data — and never the text, the caption, a button's
label, or a toast that is not one of Casa's outcome words.

Runs in a SUBPROCESS, as ``tests/test_telegram_surrogate_boundary.py`` does:
``tests/conftest.py`` installs a fake ``telegram`` stub for the unit session,
and the line is written in the request class, below every sender, which only
the real client library reaches. A real ``Bot`` sends through Casa's request
class over an ``httpx.MockTransport`` whose replies echo the text back, as
Telegram's do, and the log is Casa's own handler (``log_cid.install_logging``)
writing to a buffer. The assertion is the exact list of lines, then the
absence of the marker the text, the labels and the reply carried.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CASA = REPO / "casa" / "rootfs" / "opt" / "casa"

_SCRIPT = textwrap.dedent(
    r"""
    import asyncio, io, json, logging, sys, types

    import httpx
    import telegram

    sys.path.insert(0, sys.argv[1])
    import log_cid
    from urllib.parse import parse_qs

    from channels.telegram import TelegramChannel, _SurrogateSafeRequest, _LOGGED_TOASTS
    from output_boundary import IntentKind, TurnScope

    MARK = "MARKER-WORDS-OF-THE-CHAT"
    TOASTS = sorted(_LOGGED_TOASTS)

    def admitted(text):
        return TurnScope(id="t", cid="c", role="assistant", display_name="Test",
                         channel="telegram", message_type="channel_in",
                         ).admit(IntentKind.FINAL_REPLY, text)

    def handler(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {
                "id": 1, "is_bot": True, "first_name": "t", "username": "t"}})
        if endpoint == "answerCallbackQuery" and b"ok-0" in request.content:
            return httpx.Response(200, json={"ok": True, "result": True})
        if endpoint == "answerCallbackQuery":   # a synthetic query id, as a harness sends
            return httpx.Response(400, json={"ok": False, "error_code": 400,
                                             "description": "Bad Request: query is too old"})
        if endpoint == "sendChatAction":
            return httpx.Response(200, json={"ok": True, "result": True})
        form = (parse_qs(request.content.decode("utf-8", "replace"))
                if b"inline_message_id" in request.content else {})
        if "inline_message_id" in form:         # an inline message's edit answers `true`
            return httpx.Response(200, json={"ok": True, "result": True})
        # Telegram's reply carries the message back: its text, its caption and
        # its keyboard with the buttons' labels.
        return httpx.Response(200, json={"ok": True, "result": {
            "message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"},
            "text": MARK, "caption": MARK + " caption",
            "reply_markup": {"inline_keyboard": [[
                {"text": MARK + " label", "callback_data": "v1|resident_ask|ab12|0"}]]}}})

    def lines(buf):
        out = []
        for raw in buf.getvalue().splitlines():
            rec = json.loads(raw)
            if rec["msg"].startswith("bot api"):
                out.append((rec["level"], rec["logger"], rec["msg"]))
        return out

    async def drive(bot, ch):
        await ch.post_dm_keyboard(chat_id=42, request_id="ab12", text=admitted(MARK),
                                  options=[MARK + " yes", MARK + " no"])
        await ch.edit_dm_message(42, 7, MARK)
        await ch.send(admitted(MARK), {"chat_id": "42"})
        await ch.send_media(b"\x89PNG\r\n", "photo", "x.png", {"chat_id": "42"},
                            caption=admitted(MARK + " caption"))
        await bot.edit_message_text(inline_message_id="inl-1", text=MARK)
        await bot.send_chat_action(chat_id=42, action="typing")
        # Each of Casa's outcome words, then an answer that names a persona.
        for i, toast in enumerate(TOASTS + [MARK + " no longer has a separate chat"]):
            try:
                await bot.answer_callback_query(f"syn-{i}", text=toast)
            except telegram.error.BadRequest:
                pass
        # An accepted answer whose text only starts with an outcome word.
        await bot.answer_callback_query("ok-0", text="expired " + MARK)

    async def main():
        bot = telegram.Bot("1:AA", request=_SurrogateSafeRequest(
            httpx_kwargs={"transport": httpx.MockTransport(handler)}))
        ch = TelegramChannel(bot_token="1:AA", chat_id="42", default_agent="assistant")
        failures = []
        async with bot:
            ch._app = types.SimpleNamespace(bot=bot)

            debug = io.StringIO()
            log_cid.install_logging(stream=debug, level=logging.DEBUG)
            await drive(bot, ch)
            got = lines(debug)
            print("debug:", got)
            want = [
                ("DEBUG", "channels.telegram",
                 'bot api sendRichMessage status=200 bot=1 chat=42 message_id=7 '
                 'callback_data=["v1|resident_ask|ab12|0","v1|resident_ask|ab12|1"]'),
                ("DEBUG", "channels.telegram",
                 "bot api editMessageText status=200 bot=1 chat=42 message_id=7 callback_data=[]"),
                ("DEBUG", "channels.telegram",
                 "bot api sendRichMessage status=200 bot=1 chat=42 message_id=7"),
                ("DEBUG", "channels.telegram",
                 "bot api sendPhoto status=200 bot=1 chat=42 message_id=7"),
                ("DEBUG", "channels.telegram",
                 "bot api editMessageText status=200 bot=1 chat=- message_id=- "
                 "inline_message_id=inl-1"),
            ] + [
                ("DEBUG", "channels.telegram",
                 f"bot api answerCallbackQuery status=400 bot=1 query=syn-{i} "
                 f"toast={json.dumps(t, ensure_ascii=False)}")
                for i, t in enumerate(TOASTS)
            ] + [
                ("DEBUG", "channels.telegram",
                 f"bot api answerCallbackQuery status=400 bot=1 query=syn-{len(TOASTS)}"),
                ("DEBUG", "channels.telegram",
                 "bot api answerCallbackQuery status=200 bot=1 query=ok-0"),
            ]
            if got != want:
                failures.append(f"debug lines differ: {got!r}")
            # The marker is in the text, the caption, the button labels (sent
            # and in Telegram's reply) and a toast that names a persona.
            if MARK in debug.getvalue():
                failures.append("the chat's words reached the debug log")
            if "✔" not in TOASTS or "expired" not in TOASTS or "already answered" not in TOASTS:
                failures.append(f"an outcome word a harness reads is not logged: {TOASTS}")
            if "1:AA" in debug.getvalue():
                failures.append("the bot token reached the debug log")

            info = io.StringIO()
            log_cid.install_logging(stream=info, level=logging.INFO)
            await drive(bot, ch)
            print("info:", lines(info))
            if lines(info) or MARK in info.getvalue():
                failures.append(f"a line at INFO: {info.getvalue()!r}")
        assert not failures, "\n".join(failures)
        print("OK")

    asyncio.run(main())
    """
)


def test_a_posted_card_leaves_its_message_id_and_callback_data_at_debug_never_its_text():
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(CASA)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stdout.strip().endswith("OK"), proc.stdout
