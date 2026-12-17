---
last_reviewed: 2026-12-03
---

# The scratchpad

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

The `scratchpad` tool of a delegated client and of a specialist's own conversation: which
client has one, whose pad it reaches (in a role's main session, the main's or the calling
helper's), when a pad goes, its operations and the size of its replies;
and `POST /internal/broker/pad`, the route by which a plugin's own code fills and reads
the same pad. The call record that route checks is
[`plugin-operator-calls.md`](plugin-operator-calls.md). The delegated runner it is attached in is
[`delegation.md`](delegation.md); the binding that keeps a long request's conversation is
[`plugin-continuations.md`](plugin-continuations.md). Residents and the bridge have no pad, because nothing attaches one to their clients.

## Mental model

**A pad is a text buffer in the main process's memory, under a key fixed when its client is
built.** `_run_delegated_turn` calls `scratchpad.attach` with the run's session id, and that
builds a tool server for this one client around that value. No tool argument names a pad, a
delegated client's handler reads no context variable and asks no registry, and a pad has no file,
so a call cannot reach any pad but its own client's. A continuation has the binding's session, so all turns of a
request share a pad; a relay or nested turn has its own session, so never its worker's.

**In a role's main session each helper has a pad of its own.** A main's helpers
([`role-trees.md`](role-trees.md)) are sub-agents in the main's own client, so they call the
same tool of the same server. The main's pad is under the conversation's key; a helper's is
under `helper_key(key, id)`, that key joined with the helper's id, which no session key can
spell. Still no argument says who calls. The build of a specialist main's options
(`Agent._build_specialist_session_options`) makes one `scratchpad.PadCallers` and gives it
to both sides: the tree hook, which sees each call's `agent_id` and the call's id before the
call runs, records one against the other; the pad's handler reads the id of the request it
is serving from the request's metadata (`claudecode/toolUseId`, as the pinned CLI writes
it), takes the entry out and works on the main's pad or that helper's. A request with no
id, an id with no entry, and an id the table has seen twice are refused ("This call could
not be checked…") and change nothing. A client built again has a table of its own; the
pads stay in `PADS`, so a helper continued by its id finds its notes. A resident's main has
no pad, so neither have its helpers; a delegated client is given no table and works on its
one key. A helper is told of its pad in its own rules
(`role_tree.WORKER_PAD`), only when its session has one.

**It holds what a summary might drop.** It lasts through compaction and through the later turns
of its conversation, and the model decides what goes in it. The attach adds one line to the
client's system prompt saying so, in code, so every delegated specialist is told with no plugin
or role change. The CLI pins a session's system prompt when the session is created
([`turn-loop.md`](turn-loop.md)), so a session created without the line stays without it.

**A conversation's first turn opens its pad with a brief.** `attach` seeds a `## brief` section
with the task the run was given and, when the turn carries them, the operator's own words
(`handoff.operator_words`), so a list he sent is in the pad before the model types any of it. Only
a pad that does not exist yet is seeded, and only a turn that is not a continuation passes a task: a
continuation reads the request's pad as the model left it, and one resumed after a restart starts
with none. A line of either beginning `## ` is kept with one leading space, so the brief stays one
section.

**The tool has its own server, `casa-pad`.** `casa-framework` loads eagerly, so a tool there costs
its schema in every session; this server stays deferred and only its name loads until the model
searches for it. A role with `session.long_runs: true`, a mechanical stand-in for "its requests
are long conversations", gets the server with `alwaysLoad`, since tool search loses a schema at
each compaction. The grant is added in code after the role's own lists are read, so a role file
neither grants it nor needs to; a role that lists it in `tools.disallowed` gets no server, grant
or line.

**One decision per specialist session** (`specialist_session.session_env_and_pad`). A
delegated run and an agent's own conversation in its own chat ([`own-voice.md`](own-voice.md))
get their extras from one function: the long-run compaction window for a `long_runs` role, the
pad keyed by the session (none for a stored call), applied by
`SessionExtras.apply`. A delegated run's pad is its run's session; a conversation's is its
session key, kept while that session lives and released with its helpers' pads when the
session ends — `/new` (`session_registry.reset_channel`, once the old client has closed), or
a fresh session — unless a binding still holds it (`release_pad`). The window of every role's
main session, whatever `long_runs` says, is set apart from this, by `Agent._as_main`
([`role-trees.md`](role-trees.md)).

**A plugin's code can fill the pad with no model in between.** Page text or a downloaded list
can be long, and a model that relays it retypes it. During a `callsCasa` call
([`plugin-operator-calls.md`](plugin-operator-calls.md)) the plugin's code posts
`{"client", "op", "section", "text" | "offset"}`, and optionally the call's `"tool_use_id"`, to `POST /internal/broker/pad`: `write` replaces
one named section, creating it when missing, `append` adds to it, and both answer the section's
`{"lines", "bytes"}`; `read` answers `{"text", "next"}`, at most 30,000 characters of the section
from `offset`, with `next` null at its end. A refusal is `{"error", "message"}`. The pad is found
the way the tool's is, never by a name: `attach` registers the client's broker id
(`CASA_BROKER_CLIENT` in its env) for the key it builds the tool around, and the route answers only
while the call record finds a call of that client in flight: the one the optional `tool_use_id`
names, or with none its only one. The registration goes when the conversation's pad is
released. A line of the plugin's text beginning `## ` is stored with one leading space, so page text
cannot split itself into sections or reach past the one it was sent to.

**In a main's client the route asks whose call it serves.** The contract for a plugin: name
your call to reach the caller's pad; an unnamed request reaches the main's pad or is refused.
A request that names its call works on the pad of whoever made that call, by the record the
admission hook made of it: a helper's when the record carries a helper's id, else the
main's. A request that names none is found as on every route and served, from the main's pad, only
when the call found is the main's own; when it is a helper's it answers `ambiguous_call`.
A named request whose id that client has opened a record under twice answers
`ambiguous_call` for the rest of the client's life (`OperatorCalls.reused`). So a plugin that
sends no id is served for the main's own calls, and a helper's plugin calls reach the
helper's pad only through a plugin that forwards the id: the browser specialist's does from
its v0.1.36.

**A conversation has no single end, so a few deletes and one idle expiry.** A run with no binding
takes its pad with it. A binding keeps its session's pad (`BindingStore.holds_session`); the pad
follows a session the binding adopts and goes when the last binding naming the session is dropped.
A request's stop or end deletes nothing, because two requests of one turn share a binding and a
session. Any other pad goes after a day unused, each by its own last use, checked each
time a client attaches a pad and at every pass of the pool's sweep
(`SdkClientPool._sweep_once`, once a minute), and never while a kept binding owns it: a
request can write notes, wait longer than a day, and resume. A helper's end deletes
nothing, since a helper can be continued by its id: its pad goes with its conversation's,
or after its own idle day.

**Operations are plain Python on lines, and one script.** `read`, `write`, `append` and
`search`: the pad keeps and finds text. There is no pattern language: `search` matches a
substring in any case. Only a newline ends a line. A section starts at a line beginning `## `,
also in pasted text, and each change's reply says when one appeared; `section` names one and
`""` is the lines above the first. A write replaces its section, so nothing needs deleting: a
section is emptied by writing it with no text. Computing over the pad is `run`: a Python
script the model writes, run once over the sections in a confined process and written back
all at once, only on exit 0 and only when the pad did not change meanwhile
([`script-runner.md`](script-runner.md), where `PadStore.snapshot` and `PadStore.apply` and the
stamp each pad carries are described). `run` takes `text` and `chars`, never `section`, and
its reply carries the page-text sentence like a read's.

## Contracts & invariants

**INV-PAD-001**: The `scratchpad` tool takes no argument that selects a pad and refuses any it does not declare; a delegated client's tool works only on the key it was built with, its run's session, so two sessions have two pads and a relay turn cannot read its worker's; in a role's main client it works on that key for the main's own call and on that key joined with the calling helper's id for a helper's, the caller being the one Casa's tree hook recorded for the call's id, and a call whose caller is not established that way is refused and changes nothing.

Enforced by `scratchpad.attach`, whose handler closes over the key and, given a
`PadCallers`, takes the caller out by the id in the request's metadata (`_call_id`); by
`SCHEMA`, which is the same in every client; by `hooks.tree_matcher`, which records the
caller of each pad call it lets through and reads nothing of its input; by
`Agent._build_specialist_session_options`, which makes one table per build and gives it to
the attach and to `Agent._as_main`, which refuses options carrying a pad with none; and by
`tools._run_delegated_turn`, which passes `run.session_id` after choosing between resume
and fresh.

What it does not cover: two runs that share one session, one request's turns, or a
sub-agent of a client that is not a main's, share its pad by design; the agent's lane
serialises its uses ([`agent-lane.md`](agent-lane.md)). In a main's client the two ids are
taken as the pinned CLI gives them (`test-local/real-cli` measures that they are one id):
an id the CLI gave two calls of one client serves neither, and a call that waits more than
five minutes between its hook and its request can lose its entry and be refused.

**INV-PAD-002**: Every `scratchpad` reply stays under 50,000 characters, the size past which the CLI's documentation says a reply goes to a file, whatever the pad holds or the call repeats, and a reply from an identified pad that exists opens with its shape, naming at most 20 sections; a read gives at most 100 lines or 8,000 characters unless asked for more and at most 40,000 characters, cuts a long line at 2,000 with the offset that reads on, says what comes next, and a search gives at most 40 lines cut at 300 with its true total.

Enforced by `_op_read`, `_read_line`, `_window`, `_shape`, `_quote` and the constants beside them. A write
that would pass 1 MiB is refused with the sizes, never truncated.

**INV-PAD-003**: `BindingStore.adopt` moves the session's pad to the session it adopts, leaving a copy only when another binding still names the old session.

Enforced in `BindingStore.adopt`, the one place a binding changes session: a fresh session is where
the model needs its notes most.

**INV-PAD-004**: A delegated run's pad goes when the run returns, raises or is cancelled unless a kept binding names its session; a binding's pad goes when the last binding naming the session is dropped; a conversation's pad goes with the pads of its helpers when the conversation is reset, after its old client has closed, and when a fresh session is built for it; a pad unused for 24 hours goes, by its own last use, unless a kept binding names its key; and a request's stop or end, and a helper's end, delete no pad.

Enforced by the `finally` of `tools._run_delegated_agent`, by `BindingStore._prune_and_save_locked`,
the one place a binding is dropped, by `session_registry.reset_channel`, which calls
`release_pad` once after the reset's listeners have closed the old client and still under
the session's gate, by `PadStore.discard`, which takes a key's pad, every pad of a helper
under it and its client ids whether or not the key still has contents, and by
`PadStore.expire`, asked with `holds_session` at each attach and each pass of
`SdkClientPool._sweep_once`. A binding
past its life counts as kept until a write prunes it, since `BindingStore.get` can still revive it
until then.

What it does not cover: a pad whose owner is gone stays in memory until the next pass of a
pool's sweep; it is unreachable meanwhile, because nothing derives its key. Expiry takes
contents only and leaves the client's registration, so a live conversation's next write
opens a pad again; and when a binding still names a session at its release, that
session's helpers' pads stay until their own idle day.

**INV-PAD-005**: A stored call's client, and one whose role disallows the tool, has no pad tool, no grant and no line about the pad in its system prompt; every other delegated client has all three.

Enforced by the one `parent.get("stored_call")` check around `scratchpad.attach`, keyed as the
stored call's memory skip is, and by `attach` itself for a role's `tools.disallowed`.

**INV-PAD-006**: A `scratchpad` write or append that would make a second section of one name, and an operation that names a section two sections share, changes nothing and says why, on the tool and on the pad route alike.

Enforced by `_kept`, which every change of the tool and of the route passes before it is stored,
and by `_named`, which every operation that takes a section asks; the route answers
`duplicate_section`. A section's name is its whole identity, so a second one would
leave a later read unable to say which it means; a name that is used once stays free to write.
Text whose first line is the named section's own mark is that section's text (`_place`): the mark
is not written twice, so such a write makes no second section (the route holds its marks first, so
this applies to the tool). Line counts are of lines as `_split` makes them.

**INV-PAD-007**: A delegated run that is not a continuation opens its pad, when none exists under its key, with one `## brief` section holding its task and, when the turn has them, the operator's own words; a continuation writes no brief, and a pad that exists is never seeded.

Enforced by `PadStore.seed`, which writes only under a key with no pad, by `scratchpad.attach`,
which seeds only when given a task and only after the role's `tools.disallowed` check, and by
`tools._run_delegated_turn`, which passes the task and the words only when the turn has no
`ConversationTurn` or one that names no binding. A relay or nested turn is a conversation of its
own, so it gets a brief of its own. A follow-up delegation names no binding and resumes the
session of an earlier task ([`delegation-follow-ups.md`](delegation-follow-ups.md)), so it passes
its brief, which, as for any brief, opens a pad only where the session has none at that moment.

**INV-PAD-008**: `POST /internal/broker/pad` reaches only a pad of the conversation whose tool was built for the broker client id the request presents, which `attach` registers from the client's env, and answers only during a call of that client in flight — the one the request's `tool_use_id` names, or the client's only one when it names none; in a role's main client a request that names its call reaches the pad of that call's caller as Casa recorded the call, a request that names none reaches the main's pad and only when the call found is the main's own, and a named request whose id that client has opened twice is refused; no field of the request selects a pad, an id registered for two pads reaches neither, and a read gives at most 30,000 characters of one section with the offset that reads on.

Enforced by `PadStore.register`, called only from `attach` after the role's `tools.disallowed`
check, with the mark of a main's client when the attach is given a table; by
`PadStore.from_plugin`, which reads the key from the registration and a helper's id only
from its caller; and by `operator_calls.build_pad_handler`, which asks `CALLS.find` first
and, for a main's client (`PadStore.serves_helpers`), passes the found record's `agent_id`
for a named request, refuses an unnamed one whose record is a helper's, and refuses a
named one `OperatorCalls.reused` knows. The registration is dropped when its conversation's
pad is released (`discard`, a move that keeps no copy); idle expiry leaves it. A client
whose role disallows the tool, and one no `attach` saw (a resident's), answers `no_pad`.

What it does not cover: the route trusts the body's client id exactly as the other broker routes
do; any process that can reach the internal socket and knows a live id could use it. A
request that names no call cannot be tied to the call that sent it: a late one from a
helper's call that arrives while the main's is the only call in flight is served from the
main's pad, as every unnamed request of the client is, and a late one of the main's that
arrives while only a helper's call is open is refused. And plugin code that serves several
calls of one client can name another live call's id: helpers' pads are kept apart from each
other's models, not from the plugin's own code, which already sees every call's content.

**INV-PAD-009**: Text the pad route writes or appends keeps its lines, but a line beginning `## ` is stored with one leading space, so a plugin's text never starts a section.

Enforced by `_held`, through which the route passes every text it stores and the brief passes its
task and words. The section a route request names is created with its own mark, so a section can
come only from the request's `section`, which names one, on one line.
Page text in a pad reaches the same model that read it: no new reader, sender or network route. What
changes is that the text outlasts forgetting, can read as the agent's own note after a summary, and
can come back in a continuation turn with no operator words, where each action is still checked at
the send. A `read` or `search` reply carries one fixed sentence saying so; nothing is scanned or
marked, and a page can still talk the model into storing and later obeying something. A delegated
agent can copy pad text into its result, which already reaches the assistant by design.

## Failure behavior

**A restart empties every pad.** Pads are memory and each start is a new
process, while bindings and transcripts survive, so a delegated conversation can resume with no
pad. The tool then answers `No pad for
this conversation`, naming the start time, and the model rebuilds from its source. A `run`
is the exception: with no pad its script runs over an empty snapshot of its own, and once the
script has run the reply opens with `NO_PAD_AT_START`, the same reasons and `RAN_ON_EMPTY`.
Nothing is under the key during the run; `PadStore.create` makes the pad only from a result
that has lines, and refuses when a pad appeared meanwhile, which is left as written, or when
the conversation ended or moved to another key meanwhile (the run's token from
`PadStore.begin` is then no longer the key's). So a
script that only prints (a calculation, which the tool's description and the prompt lines
name) needs no pad and leaves none. A pad's words are
in the session's transcript like any other tool output, kept with it
([`persistent-state.md`](persistent-state.md)).

**A refusal is a tool error the model can read,** and changes nothing. A pad written to after it
expired or after a restart starts empty; each reply's shape shows that.

## Extension points

Attach a pad to another surface by calling `scratchpad.attach` where that surface opens its client,
with a key that surface owns, and by giving that surface's owner the delete. A surface whose client
carries a broker id gets the pad route with it. A surface whose client has helpers that may
call the tool (a main) passes a `PadCallers` and gives the same object to its tree hook. `attach` is the only
way to the tool: it is not in `CASA_TOOLS`, so the bridge cannot serve it and the ledger does not
enumerate it.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/specialist_session.py`
- `casa/rootfs/opt/casa/scratchpad.py`
- `casa/rootfs/opt/casa/tools.py::_run_delegated_agent`
- `casa/rootfs/opt/casa/plugin_bindings.py::BindingStore.holds_session`
- `casa/rootfs/opt/casa/operator_calls.py::build_pad_handler`

**Tests**
- `tests/test_scratchpad.py`
- `tests/test_scratchpad_lifetime.py`
- `tests/test_scratchpad_route.py`
- `tests/test_scratchpad_helpers.py`
- `tests/test_specialist_session.py`

**Related**
- [`architecture/plugin-operator-calls.md`](../architecture/plugin-operator-calls.md)
- [`architecture/delegation.md`](../architecture/delegation.md)
- [`architecture/plugin-continuations.md`](../architecture/plugin-continuations.md)
- [`architecture/mcp-and-tools.md`](../architecture/mcp-and-tools.md)
- [`architecture/tools-interface.md`](../architecture/tools-interface.md)
- [`architecture/stored-call-buttons.md`](../architecture/stored-call-buttons.md)
- [`architecture/persistent-state.md`](../architecture/persistent-state.md)
<!-- END SOURCEMAP -->
