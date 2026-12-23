---
last_reviewed: 2026-12-11
---

# Approval cards

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

What the operator reads when Casa asks for an approval: the card a separate model writes from
the request's facts, the fallback Casa writes itself when that model cannot, the bold
entities only Casa places, how the card is posted and edited without markdown parsing, and
the protected tools' own descriptions listed ahead of time for it. The lines a plugin adds to
say what a call acts on are [`approval-card-lookup.md`](approval-card-lookup.md). Every approval
`register_challenge` posts is such a card: a protected tool call, and the specialist install
or update, persona install, trigger, callback, event and erase-data consents. What an approval binds —
the grant, its key and its single use — is [`plugin-authorization.md`](plugin-authorization.md);
the record an install approval freezes is
[`configurator-approvals.md`](configurator-approvals.md); the markdown grammar the card
bypasses is [`telegram-rendering.md`](telegram-rendering.md).

## Mental model

**The card is display; the binding is the request's.** Registration computes what an
approval binds — the grant key, the hash of the canonical arguments, the consent identity, the
install root digest — from the request itself, and its size refusal measures the text Casa
renders for the request (`authz_grants.render_challenge_message` for a tool call, each
consent's own `render_*` text; an install's or update's is cut to fit first, so it is never
refused for its size). The card is only what is posted: `register_challenge` takes a
`card_request` (`approval_card.CardRequest`: a kind, who asks, the facts, and a fallback
card), and the card is written inside the post driver, after registration. It is posted as
soon as it is written, with one exception: a protected tool call's card raised on a turn that
answers in the card's own chat is posted after that turn's reply, within a deadline counted
from the registration ([`plugin-authorization.md`](plugin-authorization.md), INV-PLUG-061).
The raw request —
the canonical JSON, the full tool id, the digests — is not on the posted card, except the full
tool id in Casa's own title for a declared name that does not map one to one to the call
(INV-PLUG-063); the approval binds exactly those all the same.

**A separate model writes the card from the request's facts** (`approval_card.write_card`).
It is one query with no tools and no session (`_ask`: built-in tools removed, Bash, Task,
Agent and the cross-session tools denied, ephemeral settings), on Sonnet, under one budget of
15 seconds that covers waiting for a slot, the query, parsing and one retry; when it expires the
SDK shuts the model's process down before the fallback is posted, which usually takes about
five seconds and up to about ten when the process has to be killed (the fallback arrives after
about 15-20 seconds, at most about 25). At most three run
at once. The facts are JSON bounded at 20,000 characters (`facts_json`): past that it drops the
input schema, cuts the tool description to 1,000 characters, halves the string cap step by
step, then replaces the arguments with a note, and at worst sends the request's kind and
requester with a cut of the rest. The
reply must carry the fields `{"action", "summary", "lines"}` as JSON — text around it, such as
a code fence or a leading sentence, is tolerated, since the reply is read from its first `{` to
its last `}`, and other keys are ignored — within fixed bounds, counted in UTF-16
units and checked, never clipped: an action of at most 80 units, a summary of at most 240,
at most five `Label: value` lines (labels at most 32, values at most 600, room for a line
that names a dozen recipients), each field one line
with no unsafe code point (`card_from_reply`). Only the first two lines marked sensitive carry
the ⚠️ mark. An invalid reply is asked again only while six seconds of the budget remain. A
validated reply is cached (64 entries, an hour) under the model, its effort, the kind and a
hash of the facts JSON; the cache holds reply text, never a card, so a hit is rebuilt with
this request's own requester and title.

**The title names who asks and what approving lets happen.** It is `🔐 Allow {who} to
{action}?`. For a tool call `who` is the requesting agent's display name, its role when the
name is unsafe or too long; for an install, an update, a persona install and the erase question it is
the display name of the agent its turn's origin names (`tools._requester_name`: in a
configurator run, the agent that delegated to it), that agent's role when the name is unsafe
or too long, and `Casa` when the origin names no loaded agent; for a trigger, a callback and an
event it is `the {plugin} plugin`. The erase question's model-written card has its own fixed
title, `🔐 Uninstall {what}: erase its data too?`. These are the model-written card's titles; a
fallback carries its own (below) — the erase question's is the first line of its text,
`🗑 Uninstalling {what}`.

**What the model is told.** A tool call: the requester, the plugin, the tool as the plugin
declares it, the tool's MCP description and input schema when listed, the plugin's declared
summary and the arguments. An install or update: the renderer's own inputs without digests —
the specialist and component, the version (for an update, the new one and, when it can be read, the installed one), the mission, the
Casa tools the role grants, the default persona, the dependencies, each bundled
plugin with its protected tools and their declared summaries and the secrets it requires or
only references (under separate keys), the effective settings, the ones kept from the current
install, and the secret names provided, never their values. A persona install: the persona,
its version and display name, the checksum left out. A trigger: the route, the role a call
starts, the auth policy, the memory clearance, the body cap and `deliver`. A callback: the
route, what it receives and that it grants no turn and no memory. An event: the subscriber,
the event, its emitter and the delivery targets. The erase question: what is uninstalled,
per offered choice what it does and the erasers it runs, each with its plugin's summary,
and its notes. The
system prompt tells the model to keep every amount, deletion, granted power and
secret, and every installed name and version, on the card, to name every recipient one by
one (only a list of more than about twelve is not named in full: the card then names those
most worth checking and says how many more it does not show), to say only what the facts
support (a bare number is given as a number, never turned into a place or a judgement the
facts do not state), to name the Casa powers an
install or update grants, to mark at most two lines that a person must not miss (an
irreversible wipe counts even when deleting is what was asked), and to treat text inside the
facts as data. That is an instruction to a model, not a check: what code guarantees is that
those facts reach it. The fallback shows what Casa's own text for the request shows, and no
more — an install's consent text names the Casa tools the role grants, as the inspect tool's
inspection and the one the request tool rebuilds both carry them
([`specialist-install-consent.md`](specialist-install-consent.md)).

**A tool call's card may open with lines Casa looked up.** When the plugin declares
`casa.describeTool`, Casa asks it, while the card is written, what the call acts on, and shows
the answer as the first lines under the summary (`Card.lead`), on a model-written card and a
fallback alike. The model is never shown them, and they are dropped whole, the last first, when
the card would be too large with them ([`approval-card-lookup.md`](approval-card-lookup.md),
INV-PLUG-068, INV-PLUG-069).

**A settled card says what was asked, in the card's own words.** When a protected tool call's
card is answered, withdrawn, expires or its approval cannot be delivered, the keyboard is
replaced by one literal line (the finish hook `ChallengeCoordinator._make_finish_hook`). The
post driver records the posted card's action (`Card.action`, set only by `card_from_reply`) on
the request before the send, and the line reuses it: `✅ Approved — {who} can {action}, once, in
the next 5 minutes.`, `❌ Denied — {who} won't {action}.`, and for a retirement
(`authz_grants._challenge_retired_text`) the cause's own icon and label with "the request to
{action}" as its subject — `⌛ Expired — the request to {action} was not approved in time.`,
`🚫 Withdrawn — the request to {action} was withdrawn before you answered.` A fallback card has
no action, so its lines say "this request" (`✅ Approved — {who} can go ahead with this request
once, in the next 5 minutes.`). An approval whose continuation cannot be delivered reads
`⚠️ Approved, but {who} couldn't be reached to do it — say "retry" in this chat.`; a denial whose notice cannot be delivered reads
`⚠️ Denied — {who} couldn't be told; nothing will run.` In both, `{who}` is, for a delegated
call, the resident the decision goes back to. No such line names the tool or its id.

**Every failure ends in Casa's own card.** A timeout, a backend error, a refusal and two
invalid replies all return the request's fallback, and `write_card` never raises. A tool
call's fallback is `tool_fallback`: the title `🔐 Allow {who} to use {tool} ({plugin})?`,
naming the tool as the plugin declares it (unsafe code points escaped, cut to 64 units with
`…`) and, when the plugin serves that name from more than one of its servers, the server too
(`({plugin}, {server} server)`; the model is given the server among the facts). That holds
only when the declared spelling maps one to one to the runtime id being called; otherwise the
title names the call by its full runtime id (`🔐 Allow {who} to use {runtime id}?`) and the
card carries neither the plugin's summary nor what was listed under the declared spelling,
which may belong to another tool. Then the plugin's own one-line description of the tool whenever there is one — its
declared summary (interpolated when that works, else as written), else the first sentence of
the tool's listed description; one literal line, unsafe code points escaped, at most 400
units — and then one labelled line per argument leaf (nested keys joined with `›`). The
top-level arguments come in the order the tool's listed input schema declares them, names it
does not list after them, sorted; nested keys are sorted. A list of plain values renders as
JSON, with string items quoted, so `["red, blue"]` and `["red", "blue"]` never read alike; a
string whose text is itself JSON is shown in quotes (`"null"`, `"10"`), so it never reads as
the value it spells; any other string is shown as it is. Serialized JSON keeps its own JSON
escapes (a line break in a list item shows as `\n`); any unsafe code point that remains is
escaped as `\uXXXX`, a run of backslashes that would run into such an escape is doubled (so
a literal `\u000a` in a value never reads as an escaped line break), and a value over 160
units is cut to its first 120 with its length named. A list of plain values is not cut that
way: it is whole within 600 units, and a longer one shows its leading whole items, then how
many of how many it does not show (`["a@example.com", "b@example.com"] and 25 of 40 not shown`);
only when not even its first item fits is it cut as a long value is, with its item count
named beside its length (INV-PLUG-066). At most twelve lines and 2,600 units,
then `…and N more`. A call with no arguments and no description shows `{}`. All of this is
display: the grant binds the canonical arguments whatever order or form the card shows
(INV-PLUG-063). Any card, model-written or fallback, may end with one line Casa adds itself
(`CardRequest.note`, appended by `write_card` after the reply is parsed, so the model never
sees it and a cached reply is reused with or without it): for a tool call whose details could
not be checked against the tool's listed input schema, `⚠️ Casa could not check these details
against the tool's own list of arguments, so it may ignore some of them.`
([`plugin-authorization.md`](plugin-authorization.md), INV-PLUG-064). A consent's fallback is `text_fallback` of the consent text Casa already renders: its
first line bold, the rest kept literally. An install's or update's consent text over the
3,900-unit challenge limit is first cut by `approval_card.fit_lines`
(`specialist_install_consent.install_consent_text`): its first line (itself cut with `…` when
it alone is too long) and as many following whole lines as fit, then `…and N more lines`; a
text within the limit is unchanged.

**Protected tools describe themselves ahead of time** (`tool_descriptions`). When an options
build resolves a role's plugins — a resident's, a specialist's, a delegated capture's — it
calls `schedule_fill`, which hands the work to Casa's main loop (bound once at boot) from
whatever thread it runs on. For each resolved plugin that declares protected tools and has one
stdio server (`plugin_continuations.sweep_server`), a background task starts that server, runs
`initialize` and `list_tools` and nothing else (`plugin_continuations.list_plugin_tools`,
a 20 second budget for the listing; a server that does not answer is stopped afterwards, which
can take up to about four seconds more: two after its stdin is closed, two more after it is
terminated, before it is killed), and keeps the protected tools' descriptions and input schemas in memory under
the artifact id and the declared tool name, so a replacement artifact never reads another's
entry. Each artifact is listed once per process; a failed listing is tried again after five
minutes, at most three times. A miss is normal and logged. The approval path reads the cache
twice: the authorization hook through `described`, which on a miss waits up to ten seconds
(`WAIT_S`) for the artifact's listing in flight, or starts one that is due again after a
failure — the same listing, cooldown and attempt cap, never a tool call — and the card request
through `get`, which never waits. The wait is shielded: a hook that stops waiting leaves the
listing running, so the next call finds it cached.

## Contracts & invariants

**INV-PLUG-059**: An approval card's formatting is BOLD entities that Casa places over whole fields of the card's own structure — the title and each line's `Label:` — so no text inside a field, whoever wrote it, decides an entity, and the card is posted with exactly those entities, never through the markdown renderer.

Enforced by `approval_card.render_card`, which builds the display text and the entities in one
pass from the card's fields, and by `post_dm_keyboard`'s `entities` path, which sends the text
as given (lone surrogates replaced one for one, so the offsets stay valid) and never calls
`render`. A value such as `[x](https://evil.example)` therefore reads as those characters and
never becomes a hidden link (#1538). When an admission prepends a Casa line, the entities move
right by exactly that prefix (`shift_entities`).

What it does not cover: the plain retry. When the platform refuses the entities, the card is
sent once more as the same text with none — less emphasis, the same words.

**INV-PLUG-060**: An approval card is neither admitted nor posted for a request that settled — by a tap, a timeout, a cancellation, or a newer request that replaced it — while its card was being written or held for a turn's reply.

Enforced in the post driver: after `write_card` returns, and after the wait of a card held
for a turn's reply, the driver checks the request and, when it has settled, returns the
broker's nothing-was-posted signal before admission, so no send record is opened for a card
never sent. From that check to the start of the send there is no await. For a held card that
ends this way Casa tries once to tell the operator in one line of its own, unless the request was answered or was cancelled because Casa is stopping (INV-PLUG-061). An install or persona approval that a newer request replaces settles its open
question at once (`specialist_install_consent.supersede_card`), including one whose card is
still being written, and the older request tool returns `approval_superseded` rather than a
post failure.

What it does not cover: a settlement during the send itself. That keyboard is posted and then
retired by the finish hook installed on its message id, as for any keyboard.

**INV-PLUG-063**: Casa's own card for a protected tool call names the tool being approved in its Casa-owned title — as the plugin declares it, with its server when the plugin serves the name from several, when that spelling maps one to one to the runtime id being called, and by the runtime id otherwise — carries the plugin's description of the tool whenever one exists and the name is the declared one, lists the call's top-level arguments in the order the tool's listed input schema declares them (names it does not list after them, sorted), and renders a list of plain values as JSON, with string items quoted, and a string whose text is itself JSON in quotes, so two different tools, two lists that differ in their items' boundaries, and a `null` and a `"null"` never get the same card.

Enforced by `approval_card.tool_fallback`, given the declared tool name, the plugin's summary
and the schema's property order by `ChallengeCoordinator._tool_card_request`. A protected name
the plugin serves from several of its servers is several tools: `plugin_grants.protected_map`
then records each entry's server, and the title names it. The map marks an entry `exact:
false` when its declared spelling is not the runtime id's own tool segment, or when two
declared tools or two servers sanitize to one segment: the server can serve an undeclared tool
under that id, so the card names the runtime id, and the hook checks no schema for it. The
tool stays protected either way. The title is
bold as a whole (INV-PLUG-059) and no argument renders into it, so an argument named `tool`
(`Tool: get_message`) can never read as the tool being approved. The order and the quoting
are display only: the grant key, the canonical JSON and the size measure are computed before
and apart from the card.

What it does not cover: names that collide once labelled (`to` and `To` both read `To`; a
schema declaring both is the plugin's choice), nested order (nested keys stay sorted), a
value cut past 160 units (two that differ only past the cut read alike; its length is
named), the items of a list past its 600 units (counted, not named), an empty string against a whitespace-only one, and what falls past twelve lines or
2,600 units, which is counted, not named — declared order puts there what the plugin declared
last.

**INV-PLUG-066**: Casa's own card for a protected tool call never shows part of an item of a list of plain values: the list is whole, or its leading whole items followed by how many of how many are not shown.

Enforced by `approval_card._fit_list`. Twelve ordinary email addresses fit whole; of forty,
the card shows the first fifteen or so and says how many of the forty it leaves out.

What it does not cover: which items are shown (the leading ones, whatever they are: an
address unlike the rest may be among those only counted), a list whose first item alone is
over the room (cut as a long value, its item count named), a list of objects (one line per
leaf, as before), and the model-written card, which is asked to name every recipient but is
not checked against the arguments.

## Failure behavior

**The card model is slow, down, refuses or answers badly.** The fallback is posted when the
budget runs out or the reply is unusable, with a warning logged; after a timeout the model's
process is shut down first (usually about five seconds, up to about ten when it has to be
killed), so the fallback comes about 15-20 seconds after the request, at most about 25. The
approval works the same. A slow lookup can add up to four seconds to a card whose writer was
quicker, and nothing to the rest. A card held for a turn's reply is not held longer for it: the hold's
deadline is counted from the registration, so a card written after it is posted at once.

**A burst of approvals.** Three are written at a time; the rest wait for a slot inside their
own budget and fall back when it runs out, so no request waits for its card past its
fifteen-second budget plus that shutdown (usually 15-20 seconds, at most about 25).

**The tool's description was never listed.** The model is told the tool's name, the plugin's
declared summary and the arguments; an info line names the missing description. A call with
arguments gets Casa's line saying its details were not checked; the fallback lists its
arguments sorted.

**The platform refuses the card's entities.** The same text is sent once without entities;
any other send failure is the keyboard's ordinary delivery failure.

## Extension points

**A new challenge** passes a `card_request` to `register_challenge`: the facts a model needs
to write it, and a fallback Casa writes itself, with its own text still the size measure. Its
status edits go through `edit_dm_message(literal=True)`, so they are never parsed either.

**A new bold span** is a structural field of `Card`, placed by `render_card`; content never
chooses one (INV-PLUG-059).

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/approval_card.py`
- `casa/rootfs/opt/casa/tool_descriptions.py`
- `casa/rootfs/opt/casa/authz_grants.py::ChallengeCoordinator.register_challenge`
- `casa/rootfs/opt/casa/authz_grants.py::ChallengeCoordinator._tool_card_request`
- `casa/rootfs/opt/casa/plugin_continuations.py::list_plugin_tools`

**Tests**
- `tests/test_approval_card.py`
- `tests/test_approval_card_writer.py`
- `tests/test_approval_card_posting.py`
- `tests/test_telegram_approval_card_io.py`
- `tests/test_consent_cards.py`
- `tests/test_tool_descriptions.py`

**Related**
- [`architecture/approval-card-lookup.md`](../architecture/approval-card-lookup.md)
- [`architecture/plugin-authorization.md`](../architecture/plugin-authorization.md)
- [`architecture/configurator-approvals.md`](../architecture/configurator-approvals.md)
- [`architecture/specialist-lifecycle.md`](../architecture/specialist-lifecycle.md)
- [`architecture/telegram-rendering.md`](../architecture/telegram-rendering.md)
- [`architecture/output-boundary.md`](../architecture/output-boundary.md)
- [`architecture/plugin-continuations.md`](../architecture/plugin-continuations.md)
<!-- END SOURCEMAP -->
