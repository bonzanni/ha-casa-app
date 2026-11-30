"""At DEBUG, each Bot API call that posts or edits a message, or answers a tap,
leaves one line naming the bot, the chat, the message id and its buttons' callback data
— and never the text, the caption or a button's label.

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
    from channels.telegram import TelegramChannel, _SurrogateSafeRequest
    from output_boundary import IntentKind, TurnScope

    MARK = "MARKER-WORDS-OF-THE-CHAT"

    def admitted(text):
        return TurnScope(id="t", cid="c", role="assistant", display_name="Test",
                         channel="telegram", message_type="channel_in",
                         ).admit(IntentKind.FINAL_REPLY, text)

    def handler(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {
                "id": 1, "is_bot": True, "first_name": "t", "username": "t"}})
        if endpoint == "answerCallbackQuery":   # a synthetic query id, as a harness sends
            return httpx.Response(400, json={"ok": False, "error_code": 400,
                                             "description": "Bad Request: query is too old"})
        if endpoint == "sendChatAction":
            return httpx.Response(200, json={"ok": True, "result": True})
        # Telegram's reply carries the message back, text and keyboard included.
        return httpx.Response(200, json={"ok": True, "result": {
            "message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"},
            "text": MARK}})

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
        await bot.send_chat_action(chat_id=42, action="typing")
        try:
            await bot.answer_callback_query("syn-1", text="expired")
        except telegram.error.BadRequest:
            pass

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
                 'bot api answerCallbackQuery status=400 bot=1 query=syn-1 toast="expired"'),
            ]
            if got != want:
                failures.append(f"debug lines differ: {got!r}")
            if MARK in debug.getvalue():
                failures.append("the chat's words reached the debug log")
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
