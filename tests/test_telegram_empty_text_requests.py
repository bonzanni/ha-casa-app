"""A call with an empty text or caption sends none.

The client library (22.8), given bot defaults, turns an empty string into an
empty list and sends it as ``[]`` (#1843): the bubble of a turn that has not
written yet read "[]", and so did the caption of a file sent without one. A
stub of the library cannot show that, so this reads the requests themselves,
of a bot the channel built, in a fresh interpreter (this process imports a
stub): the real library over an ``httpx.MockTransport``.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

TESTS = pathlib.Path(__file__).resolve().parent
CODE = TESTS.parent / "casa" / "rootfs" / "opt" / "casa"

_SCRIPT = r'''
import asyncio, email, json, sys
from urllib.parse import parse_qs
sys.path[:0] = sys.argv[1:]
try:
    import httpx
    import telegram
except ImportError:
    print(json.dumps({"skip": True})); raise SystemExit(0)
import channels.telegram as tg
from output_boundary_testing import admitted
from result_broker import compose_file_caption

sent = []


def fields(request):
    """The text fields of a request, form-encoded or multipart."""
    kind = request.headers["content-type"]
    if not kind.startswith("multipart/"):
        return {k: v[0] for k, v in parse_qs(
            request.content.decode("utf-8"), keep_blank_values=True).items()}
    parts = email.message_from_bytes(
        b"Content-Type: " + kind.encode("ascii") + b"\r\n\r\n" + request.content)
    return {part.get_param("name", header="content-disposition"):
            part.get_payload(decode=True).decode("utf-8")
            for part in parts.get_payload() if part.get_filename() is None}


def bot_api(request):
    name = request.url.path.rsplit("/", 1)[-1]
    result = True
    if name == "getMe":
        result = {"id": 111, "is_bot": True, "first_name": "t", "username": "t_bot"}
    if name == "sendDocument":
        result = {"message_id": 7, "date": 0, "chat": {"id": 42, "type": "private"}}
    if name in ("sendDocument", "sendMessageDraft"):
        sent.append(fields(request))
    return httpx.Response(200, json={"ok": True, "result": result})


_request = tg._SurrogateSafeRequest
tg._SurrogateSafeRequest = lambda: _request(
    httpx_kwargs={"transport": httpx.MockTransport(bot_api)})


async def main():
    ch = tg.TelegramChannel(bot_token="111:AA", chat_id="42", default_agent="assistant",
                            webhook_url="https://casa.example")
    await ch._rebuild()
    await ch._send_draft("42", 7, "")
    for caption in ("", "hello"):
        await ch.send_media(b"x", "document", "a.pdf", {"chat_id": "42"},
                            caption=admitted(caption))
    for name in ("", "Alex"):
        caption, entities = compose_file_caption(name, "")
        await ch.deliver_operator_file(
            42, b"x", "document", "a.pdf", caption, caption_entities=entities)
    await ch.stop()
    print(json.dumps({"sent": sent}))


asyncio.run(main())
'''


@pytest.fixture(scope="module")
def sent() -> list[dict]:
    proc = subprocess.run([sys.executable, "-c", _SCRIPT, str(CODE), str(TESTS)],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    if out.get("skip"):
        pytest.skip("python-telegram-bot not installed")
    assert len(out["sent"]) == 5
    return out["sent"]


def test_the_empty_draft_carries_no_text(sent):
    assert sent[0] == {"chat_id": "42", "draft_id": "7",
                       "can_stop": "true", "keep_on_stop": "false"}


def test_a_file_an_agent_sends_with_an_empty_caption_carries_none(sent):
    assert "caption" not in sent[1]
    assert sent[2]["caption"] == "hello"


def test_a_plugins_file_with_nothing_to_say_carries_no_caption(sent):
    # in an agent's own chat no name heads the caption
    assert "caption" not in sent[3]
    assert sent[4]["caption"] == "Alex"
