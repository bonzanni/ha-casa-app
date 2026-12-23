---
last_reviewed: 2026-12-23
---

# The lookup behind an approval card's first lines

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

How the approval card of a protected plugin tool call comes to say what the call acts on, in
the plugin's own words: the `casa.describeTool` declaration, the one call Casa makes to that
tool while the card is written, the answer it accepts, where the lines go and when they are
left out, and what a plugin author has to provide. The card itself — the model that writes it,
Casa's fallback, the bold entities, the post — is [`approval-cards.md`](approval-cards.md);
what an approval binds, and when a card is held for the turn's reply, is
[`plugin-authorization.md`](plugin-authorization.md); the result contract a declared tool must
appear in is [`plugin-result-contract.md`](plugin-result-contract.md).

## Mental model

**Only the plugin knows what an id stands for.** A tool that acts on a record takes the
record's id, and a card written from the call can show no more than that id. A plugin
therefore declares, in its manifest, one tool Casa asks:

```json
"casa": { "describeTool": "describe_call" }
```

**What a valid declaration is** (`plugin_store.manifest_describe_tool`). A tool name that the
plugin's result contract lists under exactly that spelling as a `safe` tool that consumes
nothing and does not declare `callsCasa`. It may not be one of the plugin's protected tools,
its `casa.setupTool`, its `casa.eraseTool` or its `casa.eraseDataOnlyTool`; those names are
compared as the runtime spells them, so `describe.call` and `describe_call` are one tool here.
An invalid declaration declares nothing: the store does not check the key, so no install or
update is refused and no stored plugin is dropped for it. The plugin's cards simply carry no
looked-up line, and Casa logs why, once per artifact in a process.

**One call, made by Casa itself** (`card_lookup.for_call`, `card_lookup.lookup`).
`ChallengeCoordinator._tool_card_request` puts the pending lookup on the card's request
(`CardRequest.lookup`), and `write_card` starts it. The plugin is the one whose tools were
listed under the call's own artifact id (`tool_descriptions.plugin_for`), never another version
of it. Casa starts that plugin's one stdio server with the plugin's own environment and data
directory (`plugin_continuations.sweep_server`) and calls the declared tool through
`plugin_continuations.call_plugin_tool` — no model, no session — with the protected tool as the
plugin declares it and the call's canonical arguments, the ones the grant is bound to:

```json
{"tool": "forget_account", "arguments": {"account_id": "3f9c"}}
```

No lookup is made when the declared name of the protected tool does not map one to one to the
runtime tool being called: the tool that runs may then be another one, and the card carries
nothing listed under the declared name. None is made either for a plugin that declares more
than one server, of whatever kind: the describe tool is not told which server a call is for.
A repeat of the call joins the standing card and starts
none. Nothing is cached and nothing is retried: a new card for the same call asks again, also
when the model's text for it comes from the cache.

**The answer** (`card_lookup.parse_answer`) is JSON text, the whole of it:

```json
{"lines": [{"label": "Account", "value": "Savings, Example Bank, NL12 … 3456"}]}
```

A label is 1 to 32 characters and a value 1 to 120, both strings, counted on the text as it
will be shown: line breaks, with the whitespace around them, become one space, whitespace at
the ends goes, and unsafe code points are spelled out as `\uXXXX`. A line that does not have
this shape is skipped, never cut, and the first three that do are kept. Other keys, in the
answer or in a line, are ignored. Text around the JSON makes the answer unreadable, and an
answer the plugin flags as a tool error gives no lines, whatever its text.

**The lines come first** (`Card.lead`). Each is shown as `Label: value` directly under the
summary and above the card's other lines, on a model-written card and on Casa's fallback
alike, with the label bold as every label is. Casa adds nothing: no id, no mark saying where
the line came from. The writing model is not told of the lookup; its answer is in neither the
facts, the prompt nor the cache key.

**A line never makes a card too large to post** (`approval_card.fit_lead`). Looked-up lines are
dropped whole, the last first, at two points, and the card itself is never cut for them. When
the card is written, they stay only while the rendered card, Casa's note included, is within
3,900 UTF-16 units (`LEAD_CARD_MAX`). When it is posted, they stay only while the complete text
handed to Telegram, with whatever lines admission put in front of the card, is within 4,096
units (`TELEGRAM_TEXT_MAX`); after a drop the text and its entities are rendered again, under
the one admission already made.

**One budget, beside the writer.** The lookup starts just before the card's model is asked and
runs beside it, within four seconds (`LOOKUP_BUDGET_S`) counted from its own start: starting
the server, listing its tools and the answer all fall inside it. The card is ready when both
are done, so a lookup delays a card only by the time it outlasts the writer. Who waits for
that depends on the path:

- a card held for the turn's reply: the call has been answered at once, and nobody waits. The
  hold's deadline bounds only the wait for the reply; a card still being written then is posted
  when it is written;
- a card that is not held (a call from a delegated child run, or on a turn that answers in
  another chat): the authorization hook waits for the post, and so for the lookup;
- a repeated call: it takes the standing card's timing.

These times count from the card's registration. The hook's wait of up to ten seconds for a
tool description that is not cached yet comes before it and is no part of the lookup.

**The answer does not wait for the server to exit.** It is handed over from inside the client
session; shutting the server down goes on in a tracked task. A lookup that runs out of time, or
whose card is cancelled, cancels its call and leaves that same task to end the server. Casa's
stop awaits what is left (`card_lookup.drain`), after the cards still being written
are drained, so a lookup one of them started is included. It cancels only a call still
waiting for its answer (`plugin_continuations.cancel_call`): one that has left its session is
shutting its server down by the client's own sequence, and a cancel delivered there would
switch off the step that ends the server. What has not ended after five seconds is cancelled
outright (`plugin_continuations.drain_calls`).

## Contracts & invariants

**INV-PLUG-068**: A lookup's answer reaches the card only as lead lines of the agreed shape and limits, and never the model that writes the card.

Enforced by the one reading of an answer (`card_lookup._rows` and `_lines`, which the
lookup and `parse_answer` share; the lookup calls them itself to tell an unreadable answer,
which it logs, from a readable one without lines), and by
`approval_card.write_card`, which attaches the lines after the model's reply is read or the
fallback chosen. The red cases: a fourth line allowed, only the value cleaned, a limit made
exclusive or checked before the cleaning, or the lines put among the card's facts.

What it does not cover: the arguments, which the writing model sees as the agent passed them,
a name among them included; and whether what a line says is true, which is the plugin's word.

**INV-PLUG-069**: A lookup never costs a card: without lead lines the card is the one posted without a lookup, and lead lines are dropped whole before the text sent could pass Telegram's limit.

Enforced by `card_lookup.lookup` answering every failure with no lines, by `for_call` never
raising while the request is built, and by `fit_lead` at both points. The red cases: the
error flag of an answer ignored, `fit_lead` not called before the post, the entities not
rendered again after a drop, or sizes measured with `len()` instead of UTF-16 units.

What it does not cover: time (a card may come up to four seconds later than its writer
finished), and a card too large without any looked-up line, which is posted as it is.

**INV-PLUG-070**: A lookup is one call per registered card, nothing of it is kept for the next card, it ends within one budget, and it leaves no process behind when Casa stops.

Enforced by `ChallengeCoordinator.get_or_create`, which returns a standing challenge before
any request is built, by the single wait in `card_lookup.lookup`, and by `casa_core`'s stop
awaiting `card_lookup.drain` after the cards are drained. The red cases: the budget restarted
once the server has answered `initialize`, the drain not awaited, or the drain placed beside
the stop tool's, before the cards that can still start a lookup.

What it does not cover: the server's own shutdown, which may outlast the budget in the
background without the card waiting for it; and a card raised after the stop has drained the
cards, by a call that was still waiting for its tool's listing: its lookup is not awaited by
the stop and is cancelled with the loop's remaining tasks when `main` returns.

**INV-PLUG-071**: An invalid describe declaration declares nothing and refuses nothing.

Enforced by `manifest_describe_tool` being the only reader of the key and by the store never
calling it; `for_call` takes its refusal (`describe_tool_invalid`) as no declaration. The red
cases: the `callsCasa` condition dropped, names compared as declared on either side, the
contract entry looked up by the runtime spelling, or a missing result contract not allowed for.

### What it does not cover

**A line binds nothing.** It describes the record as it was when the card was written. The
approval covers the call's arguments and nothing else
([`plugin-authorization.md`](plugin-authorization.md)): a record edited, or removed and its id
used again, between the card and the run is acted on all the same, and Casa makes no second
lookup when the approval is used. The line is there so the operator can notice a wrong record.

**The text a card is replaced with after a tap does not repeat the line.** It says what was
asked in the card's own words, as for any card. Cards for anything but a protected tool call
carry no looked-up line.

## Failure behavior

**The lookup fails.** The card is posted exactly as it would be without a lookup, and Casa logs
one INFO line naming the plugin and the reason: no single stdio server (a plugin folder that is
gone reads so too), an answer flagged as an error, no answer in time, an answer that is not the
agreed JSON, or the type of the failure (a tool the server does not list, a program that does
not start). Neither the agent nor the operator is told; nothing was lost.

**The answer is readable but has no usable line.** The card goes without; nothing is logged.
`{"lines": []}` is the ordinary answer for a call with nothing to name.

**The plugin's server answers and then lingers.** The card does not wait; the tracked task ends
the server, also when Casa is stopped meanwhile.

## Extension points

**A plugin that wants its cards to name a record** declares `casa.describeTool` and serves that
tool. It is asked about every protected call of the plugin, so it must know all of them. The
tool:

- **only reads.** It receives arguments the agent chose, before any approval, so it does no
  more than the plugin's unprotected read tools do. The housekeeping the plugin does whenever
  it opens its store is fine; anything the operator would notice, or that a protected tool
  does, is not;
- **can run in a second process** while the plugin's server is serving the agent. The protected
  call itself has been refused at that moment, but the agent's turn may go on and call other
  tools of the plugin;
- **answers within about two seconds**, its server's start included. Past four the card goes
  without the lines;
- **tells records apart.** When two share a name, the value carries what distinguishes them: a
  masked account number, a customer number, a city;
- **names a record by something the agent cannot change without an approval.** A label the agent
  may edit freely is shown only beside such a fact;
- **checks a reference to the record's content.** When the call's arguments carry one (a
  version or a digest of what is to be approved), the tool compares it with what it is about to
  describe and returns no line when they differ: the protected tool will refuse that call;
- **returns `{"lines": []}`** for a tool or arguments it has nothing to say about, and never an
  error for an id it does not know. A line saying that the id matches nothing is allowed.

A value need not be a name: "weekly backup, 14 Dec 03:00" describes a backup that has none.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/card_lookup.py`
- `casa/rootfs/opt/casa/plugin_store.py::manifest_describe_tool`
- `casa/rootfs/opt/casa/approval_card.py::fit_lead`
- `casa/rootfs/opt/casa/tool_descriptions.py::plugin_for`

**Tests**
- `tests/test_card_lookup.py`
- `tests/test_card_lookup_wiring.py`
- `tests/test_approval_card.py`
- `tests/test_approval_card_writer.py`
- `tests/test_approval_card_posting.py`
- `tests/test_graceful_shutdown_delegation_settle.py`

**Related**
- [`architecture/approval-cards.md`](../architecture/approval-cards.md)
- [`architecture/plugin-authorization.md`](../architecture/plugin-authorization.md)
- [`architecture/plugin-result-contract.md`](../architecture/plugin-result-contract.md)
- [`architecture/plugin-stop.md`](../architecture/plugin-stop.md)
- [`architecture/plugin-continuations.md`](../architecture/plugin-continuations.md)
- [`architecture/output-boundary.md`](../architecture/output-boundary.md)
<!-- END SOURCEMAP -->
