---
last_reviewed: 2026-11-13
---

# A reply written into a draft, and its Stop

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

How a reply in a private Telegram chat is shown while the model writes it — the turn's token
callback, the draft stream and its clock, the one draft call — how it ends before the reply
is sent, and what a press of the draft's Stop button does to the running turn. Which turns
get a token callback at all, and what the stream may carry, is
[`turn-loop.md`](turn-loop.md) (INV-TURN-009) and
[`output-scope-properties.md`](output-scope-properties.md) (INV-OUT-006); how the reply
itself is prepared and split is [`telegram-rendering.md`](telegram-rendering.md); what the
pool does with an interrupted client is [`sdk-client-pool.md`](sdk-client-pool.md)
(INV-TURN-002).

## Mental model

**The draft shows the reply; the reply is still one ordinary message.** A Telegram turn asks
the Claude Agent SDK for partial messages, as a voice turn does (`agent.py::_PARTIAL_CHANNELS`),
so the token callback receives the accumulated reply text as the model writes it. A
sub-agent's text is neither streamed nor folded: its in-flight deltas and its finished
messages (those carrying a `parent_tool_use_id`) are left out, while its tool calls are still
recorded. What the reply contains — the fold of the main agent's finished messages — is the
same as on a turn that never streamed. The callback
(`TelegramChannel.create_on_token`) writes that text into a Telegram rich draft (the Bot
API's `sendRichMessageDraft`), its Markdown prepared as the final reply's is, with Telegram's
own Stop button (`can_stop`, `keep_on_stop`) and a fresh non-zero draft id per turn. The draft
is there from the start of the turn: `create_on_token` starts the stream, which shows an empty
draft until the first word, so Stop can be pressed while the model is still thinking or
calling a tool. Telegram refuses an empty rich draft, so the empty one is a plain
`sendMessageDraft`, sent with `keep_on_stop` false, so a press removes it, and without a text: the
client library, given bot defaults, would send an empty one as `[]`. One with text stays in
the chat until the reply arrives. The draft never shows an answer's reply marker: admission
takes it off every stream update and holds one still being written, so the draft stays empty
until the first word after it ([`output-boundary.md`](output-boundary.md)). When the model is done,
`Agent.handle_message` ends the stream and the reply goes out through the ordinary send:
`send_response` for a reply, `send` for Casa's own line. Nothing is sent early and edited
later. Ending the stream only stops its calls: the draft goes when the bot sends a message,
or when Telegram drops it, about 30 s later; the Bot API has no call that removes one. So a
turn that sends nothing clears its draft itself (INV-TG-027).

**The model never waits on the network.** The callback releases the turn's typing lease at
its first call — until then "typing…" shows beside the empty draft — and otherwise only
stores the latest text in the turn's `DraftStream` (`channels/telegram_draft.py`). One task
per turn does the sending on its own clock: about every 0.6 s it sends the stored text if it
changed since the last send; with nothing new it re-sends the same text every 10 s so the
draft does not vanish, and stops re-sending once the text has not changed for 10 minutes,
counted from the start of the turn while the draft is still empty. A text that no longer fits one rich message (`RICH_BUDGET_BYTES` of prepared UTF-8) stops growing:
the last text that fitted keeps being re-sent under the same rules. A flood wait is slept.
The draft decides nothing about the turn.

**Where there is no draft.** A summoned turn gets no callback, because its one inline message
takes only the final text ([`guest-summons.md`](guest-summons.md)); nor does a turn in a group
or supergroup — a chat with a negative id — since a draft exists in a private chat only. A
turn minted `NoStream` (a scheduled turn, an event wake, an own-chat greeting) never asks for
one. Those replies arrive whole.

**Stop ends the reply, and in a role's main the helpers too.** A press arrives as the update
`stopped_message_generation`, which both bots ask for (`ALLOWED_UPDATES_CASA`,
`ALLOWED_UPDATES_AGENT`). The client library has no field for it, so a `TypeHandler` in a
handler group of its own (`TelegramChannel._on_stop_update`) reads it from the update's
unparsed fields. The draft id is matched as text, whichever form it arrives in, against the
drafts the channel is writing now. Every turn has a stop key of its own, a random token made
with its scope (`TurnScope.stop_key`): the draft opened for the turn keeps that scope and the
pool runs the turn under its key, so a Stop is for the turn whose draft was pressed, also when several
turns share one correlation id. The
matched stream is ended and `sdk_client_pool.interrupt_turns` asks the pooled turn in flight
under the draft's stop key to stop. Nothing is cancelled: the CLI ends the turn with the text written so
far, the pool keeps the client warm and the turn's session is published as for any turn; the
turn report carries `stopped`, and what was written is delivered as an ordinary message, with
no confirmation line. An approval card or a browsing request the turn
already started keeps running, each with its own way to end; a synchronous delegation in
flight ends because the SDK cancels the parent's tool call and the delegation's own cancel
path cancels the child. A message that still waits for its session, behind another turn of
the same conversation, is in no pool, and the pool keeps nothing for it. The press is marked
on the scope of the turn the draft was opened for (`TurnScope.stop_pressed`), whether or not
the pool finds a turn. A turn reads its mark once, when it takes its session and before
anything of it is made (`Agent._process`): one that was still waiting ends there, with
nothing written, no client and no reply, reporting `stopped`, however long it waited. In a
role's main the stop reaches only the turn Casa is running there,
and Casa relies on the pinned CLI ending, at an interrupt, every helper alive in the session:
the agent is then told, with a line of Casa's, which of them the Stop ended
([`role-trees.md`](role-trees.md)).

## Contracts & invariants

**INV-TG-023**: A turn's draft stream is ended on every way out of the model's turn — a return, a raise and a cancellation — before its reply is delivered, and that reply is one ordinary send.

`handle_message` ends the stream in a `finally` around `_process`; a stream whose end raises
is logged and the reply still goes. The draft therefore never outlives the turn, and nothing
waits on a draft to deliver the answer.

What it does not cover: what the client shows of a draft once it is ended — that is
INV-TG-027 for a turn that sends nothing; a reply too long for one message is split into
several by the ordinary send, as any reply is.

**INV-TG-027**: A turn that ends sending nothing, after its stream made a draft call, sends one silent message holding one invisible character and deletes it at once, which takes the draft off the screen — unless another draft is being written in the same chat.

`TelegramChannel.turn_finished`, the hook `handle_message` calls when it sends nothing, does
it (`TelegramChannel._clear_draft`). A message from the bot is the one thing that removes a
draft; with no notification and nothing visible in it, and deleted straight away, it leaves
no trace in the chat, the chat list or the notifications (checked on a phone). The stream's
`shown` flag is set before each draft call, so a call cut short by the turn's end counts. A
newer draft in the same chat — another turn already writing there — would be removed with
it, so then nothing is sent. A turn whose approval card follows clears its draft before the
card is posted; the card would have removed it as well.

What it does not cover: a turn whose final send fails — its draft goes when Telegram drops
it; and a failed clear, which is logged and leaves the draft to Telegram.

**INV-TG-024**: A stop update acts only on a draft the receiving endpoint is writing now, in the chat the update names — it ends that stream and asks the turn the draft was opened for to stop; every other update, and every other press, is left alone and nothing is sent.

The live drafts are keyed by draft id, each with its target chat; an entry lives from the
callback being made until its stream ends, so a press on a finished draft finds nothing. A
press that is acted on leaves one log line with the correlation id and the number of turns
interrupted, 0 when it reached none. A failure while asking the pool is logged and leaves a
turn in flight running; the press is marked on the turn's scope before the pool is asked.

What it does not cover: a turn `interrupt_turns` cannot reach — the press ends the draft and
the reply arrives whole when the turn finishes. `interrupt_turns` reaches a turn on a client a pool holds: one in its map,
or one an invalidation or the pool's own close has taken out of the map and is waiting on. It
does not reach a turn that runs outside the pool, nor one whose client a reset of its
conversation (`SdkClientPool.close_key`) or an eviction took out of the map while the turn
ran, nor one whose session is still connecting: that turn has read its mark already. A draft
opened with no turn scope in its context has nothing to mark, and only asks the pool, by its
correlation id.

**INV-TURN-016**: A turn whose winning attempt was stopped through `interrupt_turns` delivers what it wrote as its reply; when it wrote nothing it ends in silence — never Casa's line for a silence after consumed retries — and records no verdict on the health of the session it resumed.

The CLI closes an interrupted turn with an error result; `_process` reports the attempt as
`stopped` and the error result as none, so no reader takes the stop for a fault. A silence
the operator asked for says nothing about the session either way, which is why the
resume-health note is skipped rather than reset.

What it does not cover: a stop request that lands as the turn ends — the text may then be
complete, and is delivered as written.

## Failure behavior

**A draft call fails.** Logged once per stream as a warning and never retried: the text
counts as sent, and goes out again only as new text or at the next re-send. The turn is
untouched.

**The draft call is refused for unadmitted text, or the channel is not started.** No call
is made (INV-OUT-001 in [`output-boundary.md`](output-boundary.md)); the stream carries on.

**The final send loses its acknowledgement.** As for any reply: the send raises, and a
one-shot notice at its head is released for re-offer (INV-TG-006 in
[`telegram.md`](telegram.md)). Whenever the final send fails, the reply is not delivered: its
text was only in the draft, which Telegram removes on its own, and Casa does not send it
again — after a timeout Telegram may already have taken the message, and a second send would
show the reply twice.

**The interrupt cannot be delivered.** The pool withdraws its mark and the turn goes on; the
draft is already ended, so the reply arrives whole.

## Extension points

**Another channel that streams** joins `_PARTIAL_CHANNELS` and returns a callback from its
`create_on_token` whose `end` attribute stops what it shows; `handle_message` calls it before
delivery.

**Another way to stop a turn** calls `sdk_client_pool.interrupt_turns` with the turn's
stop key; the turn then ends through its normal end, as a Stop press does.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/channels/telegram_draft.py`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel.create_on_token`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._send_draft`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._on_stop_update`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._clear_draft`

**Tests**
- `tests/test_telegram_draft_stream.py`
- `tests/test_telegram_empty_text_requests.py`
- `tests/test_silent_turn_draft_clear.py`
- `tests/test_telegram_stop_update.py`
- `tests/test_turn_stop.py`
- `tests/test_sdk_pool_stop.py`
- `tests/test_agent_partial_streaming.py`

**Related**
- [`architecture/telegram.md`](../architecture/telegram.md)
- [`architecture/turn-loop.md`](../architecture/turn-loop.md)
- [`architecture/turn-faults.md`](../architecture/turn-faults.md)
- [`architecture/sdk-client-pool.md`](../architecture/sdk-client-pool.md)
- [`architecture/output-boundary.md`](../architecture/output-boundary.md)
- [`architecture/output-scope-properties.md`](../architecture/output-scope-properties.md)
- [`architecture/guest-summons.md`](../architecture/guest-summons.md)
<!-- END SOURCEMAP -->
