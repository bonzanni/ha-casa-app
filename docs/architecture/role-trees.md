---
last_reviewed: 2026-12-03
---

# A role's main session, its helpers and its colleagues

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

A role's *main* can start background helpers of its own role and write to other mains.
This document covers its turns, options, prompts, recipient check, helper calls and records,
stream reader, Casa's lines, session lifetime and loss. It does not cover the pool every session runs on
([`sdk-client-pool.md`](sdk-client-pool.md)), a resident's delegation and its `<delegates>`
block ([`delegation.md`](delegation.md)), a specialist's own chat and the tasks it runs
there ([`own-voice.md`](own-voice.md)), or the draft and the Stop key
([`telegram-reply-drafts.md`](telegram-reply-drafts.md)).

## Mental model

**A main is an agent's pooled Telegram conversation with the configured operator.**
`Agent._main_identity` decides it once per turn: a Telegram turn that takes the pooled path
(a scheduled turn and a webhook one-shot do not), whose chat is the operator's private chat as
configured now, for an agent that has a chat (`role_tree.has_chat`: a resident on Telegram,
or a specialist that declares its own chat) while its bot has an id (`Agent._own_main`). His
summons in a group belongs to it — the turn's chat is his own — and so does a turn Casa
itself starts in his chat. Voice, a webhook, a scheduled turn, a group chat, someone else's
chat and a friend's summons are not a main's, and with no operator configured no chat is.
The identity (`role_tree.MainIdentity`) is fixed for the session's life: its bot is the
agent's own, Casa's for an agent with none, whatever bot a turn was born on; its session name
is `<role>-<person>` (`role_tree.main_name`), which is how another main addresses it.

**The tools of a tree are added for a main alone, in two builders.** The two
builders of an agent's own chat (`Agent._build_options` and, for a specialist,
`tools._build_specialist_options` through `Agent._build_specialist_session_options`) build a
main with: `Agent`, `SendMessage` and `TaskStop` offered (`role_tree.MAIN_BUILTINS`) and
`SendMessage`, `Agent` and `Task` left undenied (`claude_runtime.main_session_disallowed`);
messages from other sessions accepted (`main_session_settings`); the session's name and the
echo of what Casa writes (`main_extra_args`: `--name`, `--replay-user-messages`); one helper
definition, `<role>-worker`, a background sub-agent with the session's own skills and tools
less the tools of Casa's it would be refused (`role_tree.worker_casa_tools`, set as the
definition's `disallowedTools`), on the full model id the role's `session.helper_model`
names, else the main's, at Casa's effort for it (`config.effort_for`); the tree hook and the compaction hook (`hooks.tree_matcher`,
`hooks.main_compaction_matcher`); the long-session compaction window
(`claude_runtime.long_session_env`, so the CLI compacts a
long conversation well before its model's whole window), whatever the role's
`session.long_runs`; and, for its plugins, `CASA_SESSION_KIND=main`
(`result_broker.broker_env`). A specialist's main is also granted `send_message` in code
(`tools._send_message_grants`), so it can post in its chat whatever turn is running. Every
other session keeps the clamps, and is offered `TaskStop` or `Agent` only where its role's
own configuration grants it (INV-MCP-016 in [`mcp-and-tools.md`](mcp-and-tools.md)).

**Who may write to whom comes from the lists, read both ways.** `role_tree.reach(role)` is
every role on *role*'s own `delegates` list and every role whose list names *role*, among the
loaded roles that have a chat; where each lists the other, *role* reads its own entry. A
resident's list is its `delegates.yaml`; a specialist's is kept beside its install and set by
the configurator's `specialist_set_delegates`
([`tools-interface.md`](tools-interface.md)). The configurator and every role without a chat
are never colleagues; a resident still reaches the ones on its list by `delegate_to_agent`.

**A main is told its rules and its colleagues; a helper is told its own.** After the role's
own prompt a main reads `role_tree.MAIN_RULES`: of its work a helper could do, a step or two
itself, longer to a briefed helper, then end the turn; continue a helper by its id, not start
another; a helper's request is its own; ask a colleague by message; no courtesy replies; what
it writes in a turn the SDK starts for a helper's message or end, or a colleague's, is not
shown, so there it uses `send_message`. Then, for an agent that holds `delegate_to_agent`,
when to use it (`DELEGATE_RULE`), then `<colleagues>`: one line per colleague,
`- <session name> (<display name>): <purpose>`, or `may ask you about <purpose>` for one that
only lists it (`role_tree.colleagues_block`). A main's `<delegates>` lists only the
roles it cannot write to, and only when it holds the tool. All of it is the main's structural
prompt surface (INV-TURN-012, [`turn-loop.md`](turn-loop.md)). A helper gets the role's own
prompt (`tools.role_prompt`: no memory view, no chat), then `role_tree.WORKER_RULES`: that
prompt's scope and rules bind it; never talk to the person; end with what it needs; report
answer, checks, gaps and what it showed him; and the memory reads it can call and, where
its session has one, its own pad (`role_tree.worker_callable_tools`).

**One reader follows a main's stream for the client's whole life.** A main has turns the SDK
starts by itself — a colleague's message arrives, a helper finishes — so its client
(`ManagedSdkClient` with a `role_tree.TreeBinding`) reads `receive_messages()` in one task
started at connect, in the context the connect captured, where `role_tree.tree_var` is bound
(the SDK runs a hook in that context, so a hook of a main finds its tree and a hook of any
other session finds none). The reader never takes the client's lock: it takes each frame
into `TreeState` (a turn runs from an `init` to its result; a helper, a `local_agent` task,
lives from its start to its terminal update or notification; a background shell command is
not a helper), costs each result once, tells the agent of each `init`, helper start, helper
end and result (`Agent._on_fact`, which logs the cost of a turn the SDK started and marks the
session used), and hands a turn of Casa's the frames that are its own. When the client
reads a cancelled turn of Casa's out to its result, it logs that turn's end with its cost. Casa relies on what
the pinned CLI does: every turn begins with an `init` frame and ends with a result, one for
one.

**A turn Casa starts in a main is a submission in three stages.** Its message waits,
unwritten, for as long as it takes, until no turn is running (`_write_when_quiet`); it is
then written with a uuid; and it is the running turn's from the stream's echo of that uuid to
the next result. Until the echo, any call in the session runs under a record of Casa's own
(`Agent._between_turns`: a line of Casa's with nothing in it, built anew each time), never
under his; at the echo the turn's own record goes in (`_take_up`). A turn that began after the
write and ends without the echo, in an error or carrying an API fault, is taken as his answer
unless something shows it to be another's. Helper frames (with a `parent_tool_use_id`) never
reach his reply. When a colleague's message or a helper's result shared the turn that
answered him, the turn is *private*: his summons in a group is then answered in his own chat
and the group is told so ([`guest-summons.md`](guest-summons.md)).

**What a turn Casa did not start does, it does on purpose.** Such a turn posts nothing of its
text; the agent posts with its tools. It is not captured into memory. A call made in it, or
between turns, runs under a record of Casa's own: nothing that needs a message of the
person's runs under it, and a protected call's card is posted at the call, its grant identity
the operator as configured now on the record's bot and chat, its approval addressed back to
the agent (`authz_grants._note_identity`; [`plugin-authorization.md`](plugin-authorization.md)).

**A helper's call is judged by its own record.** Every hook of a main is wrapped last
(`role_tree.wrap_hooks`) so that a call carrying a helper's `agent_id` runs under that
helper's record (`Agent._worker_origin`, built at its first call and kept until it ends),
whatever turn is running meanwhile. Casa's records of a main's plugin calls carry no expiry:
they are closed at the helper's end, at the result of each of the main's turns for its own
calls, and when the client closes ([`plugin-operator-calls.md`](plugin-operator-calls.md)).
What a helper showed the person — a delivered link, message, file or card, a status card, an
approval card — becomes one bounded line for the agent of that chat, read on its next turn
with Casa's notes: `Your helper showed him a link: “…”.` (`role_tree.record_shown`).

**Casa writes into a main with lines of its own.** `role_tree.note_message` is a turn in the
main's own conversation, on its bot and at its clearance, marked `synthetic: "tree_note"` and
carrying none of the marks of a message a person wrote. Nothing the agent answers to it is
drafted, posted or captured. The lines are: the wake line, the Stop note, the line asking
it to carry on (`role_tree.CARRY_ON_LINE`), and the line a schedule addressed to the role
writes at each fire (`role_tree.SCHEDULE_LINE` with the entry's name and prompt, marked
`schedule` and `schedule_owner`; `agent.schedule_line`). A line for an agent that has no main
now is dropped before the chat's notes are read. A schedule's line is the one line whose
turn is accounted for: where it does not run to its end in the main, Casa makes one attempt
to tell the operator (INV-TRIG-023 in [`triggers.md`](triggers.md)).

**A colleague is woken before it is written to.** The tree hook awaits `Agent.wake_main`
on the current agent. For an unopened chat, `Agent._chat_unreachable` asks the sender to
have the person open it. A closed chat or a bot that
is down is refused. A connected main is used as is. An idle one, or one idle on outdated plugin settings
(INV-TURN-018), is started by Casa's line "<sender> is about to write to you. Nothing to do yet."
Every sender waits for that turn's end and is refused if it fails or exceeds
`role_tree.WAKE_WAIT_S` (60 s). The hook adds
`hooks.TREE_HOOK_SPARE_S` (30 s). Casa counts allowed messages daily, delivered
or not (`role_tree.count_peer_message`, log `peer_messages day=… total=… from=… to=…`).
The main's fact handler (`Agent._main_client`) logs `helper_started role=… helper=…` and
`helper_ended role=… helper=… status=…` once each as the reader reports a helper's start and
end (a helper continued by its id starts, and is logged, again), and the tree hook logs
`helper_refused role=… helper=… tool=…` when it refuses a helper a tool of Casa's; no line carries a
tool's input or a message's text. Casa limits neither how many helpers a main starts nor how many messages mains exchange,
and adds no repeat check of its own: the pinned CLI itself drops an identical repeat of a
message between sessions and tells the sender, which `MAIN_RULES` tells the agent how to read.

**A main with work in flight outlives the pool's bounds.** A main's client with a turn running
or a helper alive (`ManagedSdkClient.work_in_flight`) is never closed by the idle sweep or the
age limit, never evicted by the per-agent or fleet cap, and not counted against either; its
last use is stamped at every `init`, result, helper start and helper end. A main whose
conversation is quiet past its window while work is in flight keeps it: the pool writes
`/compact` right before his message, which the CLI runs as a turn of its own
(`SdkClientPool._compacts`). Casa relies on the pinned CLI ending every compaction that ran
with a status frame reporting success before that turn's result, and on a helper alive
surviving it. After a compaction, while helpers of the main are alive, the compaction hook
adds `hooks.COMPACTED_NOTE` and one line per helper: that the context was just summarised,
that a helper doing one task carries on with it from where it was, and which helpers are
running in the conversation. The hook fires for a helper's own compaction too, with nothing
that identifies the helper, and what it returns is read by that helper, so the note is worded
to be right for a main and for a helper alike.

**Stop, `/new` and a change of wiring end work, and say what they ended.** Stop on a reply
stops only the turn Casa is running in the main: unwritten, it is withdrawn; written but not
echoed, it is interrupted at the echo; running, now. A message that still waits for the
session, behind another turn of the conversation, ends where it waits
([`telegram-reply-drafts.md`](telegram-reply-drafts.md)). Casa relies on the pinned CLI
ending
every helper alive in the session at an interrupt, their end frames before the interrupted
turn's result; the helpers alive at the stop that have ended by then are named to the agent
in the Stop note (`role_tree.STOP_NOTE`). `/new` closes the main with the reset and, when
helpers were running, the person is told in one line which it stopped
(`role_tree.stopped_line`). A reload closes the main, and only the main, of every agent whose
colleagues now read differently
(`reload._schedule_main_close`, `Agent.close_main`): a turn the SDK starts does not pass the
resume check that starts a conversation afresh on a changed prompt. The close is for the
client the main has at the reload, and waits for any turn Casa is running there; a client that a
message queued behind that turn has built by then is left open.

**A main that lost work is asked to carry on.** Casa keeps no record of a main's work. When
a main's client is disconnected with a helper alive or a turn Casa did not start still
running, the loss is reported once (`on_lost`), and the agent Casa runs for the role then
(after a reload, the replacement; for a removed role, nobody) is sent `CARRY_ON_LINE`. After
Casa starts, the agent of each Telegram endpoint is asked the same once: when the endpoint is
first ready, or, for an agent's own bot, when the lifecycle publishes the bot as bound
(`TelegramChannel.ask_agent_to_carry_on`), if its chat is open and can be posted to then. The
line is not posted, does not take the chat's notes, and runs only on a conversation that
would be resumed; a main a turn of Casa's has already resumed since the start or the loss
needs none, and while one line is on its way no second is sent.

## Contracts & invariants

**INV-TREE-001**: A message a role's main session sends — from the main or from one of its helpers — goes only to `main` from a helper, to an id of a helper's shape, or to the session name, for the same person, of a role `role_tree.reach` allows; any other recipient is refused with the names the sender may write to.

Enforced by `role_tree.recipient_refusal`, which `hooks.tree_matcher` applies to every
`SendMessage` of the session before the wake. A helper's id resolves only inside the sender's
own session, so it reaches nobody else. What it does not cover: what the message says, and
whether the colleague answers.

**INV-TREE-002**: A call a main's helper makes to a tool of Casa's own in-process servers (`mcp__casa-…`) other than the three memory reads and the scratchpad is refused; a helper keeps every other tool.

Enforced by `role_tree.worker_call_refusal` in the tree hook, for a call carrying `agent_id`.
What talks to the person or changes Casa's state is the main's, other than a helper's own
scratchpad, whose caller the hook records (INV-PAD-001, [`scratchpad.md`](scratchpad.md)).
What it does not cover: a helper's plugin calls and built-ins, which every other gate judges
under the helper's record (INV-TREE-003); and the memory reads, whose handlers read the
running turn's record.

**INV-TREE-003**: A role's main session is started only when every hook callback of its options is wrapped so that a call carrying a helper's `agent_id` runs under that helper's own record.

Enforced in the pooled attempt's build (`_attempt_pooled_turn`), which refuses a main whose
options carry an unwrapped callback (`role_tree.all_as_caller`), as it refuses one that does
not echo what Casa writes. A helper whose record cannot be built has its call denied, never
judged as the main's (`role_tree.as_caller`).

**INV-TREE-004**: In a role's main session nothing of a turn Casa did not start reaches the reply of a turn Casa started: its message is written only while no turn runs, and it is handed the frames of the turn that echoes that message, from the echo to the result.

Enforced by the reader (`ManagedSdkClient._on_frame`): no frame is handed while the message
waits, the root frames of a turn that begins after the write are held until the turn shows
whose it is, and a turn that echoes another line of Casa's or into which a colleague's message
or a helper's completion entered is somebody else's and keeps nothing. What it does not
cover: the `init` of a turn that begins after the write is handed at once, before it is known
whose turn it is; and a turn that begins after the write and ends in an error or with an API
fault without echoing it, and that nothing shows to be another's, is taken as its answer.

**INV-TREE-005**: A role's main client with a turn running or a helper alive is not closed by the pool's idle sweep or its age limit.

Enforced in `SdkClientPool._sweep_once`, which judges each client it picked again, as it is
then, right before closing it; the caps leave it out of their count and their
choice of what to evict (`_counted`, `_enforce_caps`). Once nothing is in flight it is swept
as any client is, its idle time counted from its last fact. What it does not cover: a main
that receives a colleague's message or starts a helper while the sweep is already closing it.

**INV-TREE-006**: A line asking a main to carry on never starts a conversation: where the turn would not resume one — its window passed, its prompt changed, a reset retiring it, its memory view to be rebuilt, or its resume failing before any frame — it ends with no conversation started: no session written and no memory view made for it.

Enforced under the session gate by `Agent._carry_on_due` (the same resume decision the pool
takes, and the retirement claim) and, past it, by the turn's `resume_only` build
(`_NothingToResume` before the memory view is reset and before a stale session is cleared).

**INV-TREE-007**: Nothing the agent answers to a line Casa writes into its main is posted, drafted or captured into memory; the agent posts in that turn only with its tools.

Enforced in `Agent.handle_message`, which gives such a turn no reply chat and returns before
delivery, its failure included, by its scope's `NoStream("tree_note")`, and in `_process`,
which builds no capture for it.

**INV-TREE-008**: A role's main client disconnected while a helper is alive or a turn Casa did not start is still running reports that loss exactly once, however it is closed; a reset reports nothing.

Enforced by `ManagedSdkClient._note_disconnect`, decided once when the disconnect is asked
for. A turn of Casa's own that has not echoed its message yet is not such a turn, unless a
colleague's message or a helper's completion has arrived since the last result; Casa's
own stop reports nothing either. What it does not cover: the line that follows a loss can
reach a replacement agent while the old process is still being terminated.

**INV-TREE-009**: When a turn Casa did not start, with a colleague's message or a helper's completion in it, ends in an error, Casa logs one warning and, unless stopping, makes one attempt to tell the operator.

Enforced by `TreeState.observe`, which reads an error off the result (`is_error`, an `error*`
subtype, a refusal) or an API fault off the turn's last root assistant frame, and
`Agent._on_fact`. The notice (`tools.tell_casa_notice`, Casa's bot) names the senders Casa runs
now and, delivered, is a note for them and the resident.
What it does not cover: a colleague's message that shared a turn of Casa's or waited behind a
failed one of his.

## Failure behavior

**A recipient is refused, or a colleague cannot be reached.** The call is denied with the
reason; nothing is sent and nobody is woken for a refused name. **The tree hook fails.** The
call is denied ("This call could not be checked, so it was not made. Try it again."), as a
helper's call whose record cannot be built is. **The process dies.** A message that only
waited fails as a lost connection and the conversation is kept; a loss with work in flight is
followed by the carry-on line. **The stream ends while the main is idle.** The client is
closed and the next turn connects afresh. **A compaction does not succeed.** A warning is
logged, the session and its helpers go on, and his message is answered on the conversation as
it is. **A turn the SDK started ends in an error.** The client stays as it is and
the operator is told (INV-TREE-009).
**The pool cannot take a main's turn.** The turn runs on the per-turn path, which is never a
main: its options keep the clamps, and its prompt is the main's surface its record describes.
A schedule's line is the exception: it is not run there or anywhere.
**A line of Casa's cannot be dispatched, or its turn fails.** It is logged; the person is told
nothing, and a carry-on line not taken leaves the main free to be asked again. For a
schedule's line Casa makes one attempt to tell the person ([`triggers.md`](triggers.md)).

## Extension points

**A hook added to a main's options** goes in before `Agent._as_main`, which wraps every
callback last; one added after it makes the session refuse to start (INV-TREE-003).
**Another session that should be a main** needs `_main_identity`, the two chat builders and
the source sweeps in `tests/test_main_session_options.py` and
`tests/test_cross_session_tools.py`, which pin where a main's options may be made.
**A tool of Casa's a helper may call** joins `role_tree.WORKER_CASA_TOOLS`; a helper then
keeps it when its main offers it. **A new line of
Casa's into a main** is a `note_message` with its own marks; a mark cannot replace what makes
it a note.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/role_tree.py`
- `casa/rootfs/opt/casa/hooks.py::tree_matcher`
- `casa/rootfs/opt/casa/hooks.py::main_compaction_matcher`
- `casa/rootfs/opt/casa/agent.py::Agent._main_identity`
- `casa/rootfs/opt/casa/agent.py::Agent._own_main`
- `casa/rootfs/opt/casa/agent.py::Agent._as_main`
- `casa/rootfs/opt/casa/agent.py::Agent._main_client`
- `casa/rootfs/opt/casa/agent.py::Agent._main_lost`
- `casa/rootfs/opt/casa/agent.py::Agent.ask_to_carry_on`
- `casa/rootfs/opt/casa/agent.py::Agent._carry_on_due`
- `casa/rootfs/opt/casa/agent.py::Agent._between_turns`
- `casa/rootfs/opt/casa/agent.py::Agent._worker_origin`
- `casa/rootfs/opt/casa/agent.py::Agent._on_fact`
- `casa/rootfs/opt/casa/agent.py::Agent._note_to_main`
- `casa/rootfs/opt/casa/agent.py::Agent.close_main`
- `casa/rootfs/opt/casa/agent.py::Agent.wake_main`
- `casa/rootfs/opt/casa/agent.py::Agent._chat_unreachable`
- `casa/rootfs/opt/casa/agent.py::carry_on_after_start`
- `casa/rootfs/opt/casa/agent.py::_wake_colleague`
- `casa/rootfs/opt/casa/sdk_client_pool.py::ManagedSdkClient._on_frame`
- `casa/rootfs/opt/casa/sdk_client_pool.py::ManagedSdkClient._run_main_turn`
- `casa/rootfs/opt/casa/sdk_client_pool.py::ManagedSdkClient._note_disconnect`
- `casa/rootfs/opt/casa/sdk_client_pool.py::SdkClientPool._compacts`
- `casa/rootfs/opt/casa/tools.py::_send_message_grants`
- `casa/rootfs/opt/casa/tools.py::role_prompt`
- `casa/rootfs/opt/casa/reload.py::_schedule_main_close`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel.ask_agent_to_carry_on`
- `casa/rootfs/opt/casa/authz_grants.py::_note_identity`

**Tests**
- `tests/test_role_tree.py`
- `tests/test_main_session_options.py`
- `tests/test_main_reader.py`
- `tests/test_main_turns.py`
- `tests/test_main_calls.py`
- `tests/test_main_lifecycle.py`
- `tests/test_main_long_life.py`
- `tests/test_main_carry_on.py`
- `tests/test_main_prompt.py`
- `tests/test_telegram_new_reset.py`

**Related**
- [`architecture/sdk-client-pool.md`](../architecture/sdk-client-pool.md)
- [`architecture/delegation.md`](../architecture/delegation.md)
- [`architecture/own-voice.md`](../architecture/own-voice.md)
- [`architecture/mcp-and-tools.md`](../architecture/mcp-and-tools.md)
- [`architecture/turn-loop.md`](../architecture/turn-loop.md)
- [`architecture/telegram-reply-drafts.md`](../architecture/telegram-reply-drafts.md)
- [`architecture/guest-summons.md`](../architecture/guest-summons.md)
- [`architecture/triggers.md`](../architecture/triggers.md)
<!-- END SOURCEMAP -->
