---
last_reviewed: 2026-11-30
---

# Telegram keyboards

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

The interactive keyboards of the Telegram channel: how a tap is authorised against the
request it answers, how a request is resolved once, how a settled question drops its
buttons, and how a typed reply retires the questions its conversation asked. How messages
become turns, the transports and their authentication are
[`telegram.md`](telegram.md); which bot a tap arrives on and why a lane is per bot is
[`telegram-bots.md`](telegram-bots.md). It does not cover what a namespace's own handler does
once the tap is authorised: `proposal` is [`stored-call-buttons.md`](stored-call-buttons.md),
`run_stop` [`plugin-stop.md`](plugin-stop.md), a job's buttons
[`background-job-direct-chat.md`](background-job-direct-chat.md).

## Mental model

**A tap is authorised against the request it answers.** Callback data is versioned and
carries the namespace and request id; resolution is bound to the operator the request was
posted for. A tap from someone else is refused. The parser still accepts a legacy permission
format, but a broker namespace's callback resolves only while its request lives in this
process's broker, so a button from before a restart is expired however well it parses. Ahead of
every namespace's handler, a tap on Casa's bot whose card records an agent that now declares
its own chat is answered with one line naming that chat (`_refuse_moved_card`, INV-OWN-009). The
namespaces are `_CALLBACK_NAMESPACES`; `proposal` is
[`stored-call-buttons.md`](stored-call-buttons.md). `run_stop`, an inline Stop on a browsing
request's card from an earlier version, is no broker request: it reads the durable
admission, so it still acts after a restart ([`plugin-stop.md`](plugin-stop.md)). A background job's
buttons — its questions' options and its Cancel — are no broker requests either: their data (`v1|job_q|…`,
`v1|job_cancel|…`) names the engagement and is resolved against its record, by the operator
whose job it is, and is matched before the generic parser, whose four-field shape it does not
have ([`background-job-direct-chat.md`](background-job-direct-chat.md)).

**A plain DM message retires the questions this conversation asked, and only those.** The
order in the DM path is fixed and each step is there for a measured reason: `/new` is
intercepted first and takes its own reset, which retires both halves of the operator's
attention lane; the rate limiter returns next, so a dropped message never expires a question
it will never answer; then the typed-answer retirement runs, synchronously, before the text
is dispatched as a normal turn, so the stale keyboard is edited to say the typed reply closed
it — not that it expired, which it did not — while the same text still reaches the agent. That retirement is bound twice over — to this chat's plain-ask
scope, and to the absence of the marker a machine-timed question carries. The scope binding
is not decoration: the broker's predicate cancel is namespace-wide, so a selection that
forgot it would retire another operator's live question. Authorization challenges live in a
separate scope and are untouched here, as they always were.

## Contracts & invariants

**INV-TG-002**: A callback can resolve a request only from the operator that request is bound to.

Enforced twice, deliberately. When the callback arrives, before the broker claim, a missing
or mismatched user is refused with a best-effort acknowledgement. And inside the broker
claim itself, which rejects any actor that does not match the identity the request was bound
to at registration — fail-closed on both sides, so a request registered without a bound
identity is claimable by nobody, and a future delivery path cannot forget the check. There
is no other verdict writer: the internal socket carries no verdict route.

**INV-TG-003**: A live request is resolved exactly once.

"Once" has a short afterlife: a finished request keeps a sixty-second tombstone, and a
same-key registration inside that window *reattaches to the prior outcome* instead of
creating a fresh request — so an HTTP retry sees the original verdict rather than posting
a duplicate keyboard.

Enforced by a claim-then-commit protocol in the broker: claiming marks the request, commit
validates the claim token, and finishing removes it and resolves its waiter.

What it does not cover: it does not make the keyboard edit succeed. Settlement hooks run
asynchronously, and their failures are logged rather than reversing the resolution.

**INV-TG-007**: A settled DM question drops its buttons along with its text; an edit keeps only the buttons it names.

The DM settle edit sends an *explicit empty* keyboard rather than omitting the markup.
Omitting it is not neutral: the client library drops the absent parameter, so the platform's
edit call never touches the markup and the buttons outlive the text that retired them. The
operator is then holding a live-looking control for a question that is already closed —
which is the single-attention-lane discipline broken in the one place it is most visible.

The clear is the default because every caller of the DM settle edit is a broker finish
hook, and a finish hook runs only at a terminal outcome: an answered question, an expiry, a
supersession, a shutdown. There is no mid-question repaint on this path, and an opt-in flag
is a thing the next call site forgets. An edit that names its buttons
(`edit_dm_message(buttons=...)`) carries exactly those.

A button is posted in Telegram's red style only where the caller names its position
(`post_dm_keyboard(danger=...)`, `edit_dm_message(danger=...)`). Two callers do: the memory
wipe question for its approving button and the uninstall question for its erasing choices.
Red marks a choice that deletes something for good; every other button, Approve
and Deny included, keeps the app's default look, so that a red button stays worth a second
look.

An edit is idempotent, so a DM settle edit that fails transiently is tried once more: after
flood control's stated wait (at most ten seconds), or a second after a network error. Any
other refusal, and a second failure, is logged and the edit reports that it did not land.

What it does not cover: it does not make the edit *succeed*. A settlement whose edit fails
in transport leaves the keyboard standing, and the failure is logged rather than retried
(INV-TG-003's caveat applies here too). A specialist's picture card is the exception: when
its caption edit does not land, its keyboard is still removed by a markup-only edit
(`_edit_proposal_message` calling `clear_dm_keyboard`, best effort, logged when it fails), so
only its text stays as posted. A tap on such a keyboard is still refused by the
broker as stale, so what survives is a misleading display, never a wrong outcome.

## Failure behavior

**A broker button from before a restart** is expired however well its data parses (above).
**A tap comes from someone else.** It is refused before the broker claim (INV-TG-002). **The
settle edit does not land.** The resolution stands and the keyboard may stay visible
(INV-TG-007). The channel's other failures are [`telegram-failures.md`](telegram-failures.md).

## Extension points

**A new callback namespace** needs the namespace list, the parser and formatter, the dispatch
and authorization metadata, the broker registration, and the settlement hook — six places,
none of which will tell you the others were missed.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/channels/telegram.py::_parse_callback_data`
- `casa/rootfs/opt/casa/verdict_broker.py::VerdictBroker`
- `casa/rootfs/opt/casa/channels/ask_labels.py::resolve_button_labels`
- `casa/rootfs/opt/casa/channels/ask_labels.py::render_ask_body`

**Tests**
- `tests/test_telegram_dm_settle.py`
- `tests/test_verdict_broker.py`
- `tests/test_telegram_inline_callback.py`

**Related**
- [`architecture/telegram.md`](../architecture/telegram.md)
- [`architecture/telegram-bots.md`](../architecture/telegram-bots.md)
- [`architecture/telegram-failures.md`](../architecture/telegram-failures.md)
- [`architecture/stored-call-buttons.md`](../architecture/stored-call-buttons.md)
<!-- END SOURCEMAP -->
