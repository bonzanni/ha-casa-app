---
last_reviewed: 2026-12-17
---

# Delegation follow-ups

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

A delegation that follows up an earlier one: the optional `follow_up_to` argument of
`delegate_to_agent`, which delegations can be followed up and by whom, the store that records
them (`delegation_threads.py`, `/data/delegation-threads.json`), the refusal of a follow-up Casa
cannot honour, and what a follow-up's run, pad and cost are. Everything else about launching a
delegation (the ACL, the depth cap, the concurrency limit, the lane) is
[`delegation.md`](delegation.md); how long a delegated transcript is kept is INV-ENG-028, in
[`memory-lifecycle.md`](memory-lifecycle.md).

## Mental model

**A follow-up resumes the specialist's own conversation of an earlier task.** A delegation
runs one turn of a specialist and returns. Without `follow_up_to` that turn is a fresh SDK
session, so a second delegation to the same specialist no longer has what the first one read,
asked or proposed. With `follow_up_to` — the full `delegation_id` of an earlier task the same
caller gave the same specialist in the same conversation — Casa runs this one task in the
session that task ran in, so the specialist still has its earlier work and the caller sends
only what is new: the answer to its question, or the person's agreement to its proposal. An
empty string is the same as leaving the argument out. A follow-up is still one run that
returns, with its own new `delegation_id`, and either id continues the session. The ids are in
the sync result, the `pending` result, and the completion notice the delegating agent receives,
which names the full id (`agent.py::Agent._synthesize_delegation_turn`).

**Casa keeps no content, only which session each delegation ran in.** The conversation is the
transcript the SDK already keeps in the specialist's working directory. The store
(`delegation_threads.THREADS`, `/data/delegation-threads.json`, 0600, in the private-state
inventory) holds one entry per delegation that can be followed up: its id, the specialist, the
caller, the caller's conversation, the clearance, and the session its run used. An entry lives
as long as that transcript does, and the store has no clock of its own: the entries of a session
go when a follow-up finds its transcript gone, and at most 500 entries are kept, the oldest
going first. So a thread can be followed up until its first run's transcript retention passes;
follow-ups do not extend it, because a session goes at the age of its oldest row (INV-ENG-028).

**Only a delegation to a specialist, in a conversation, can be followed up**
(`tools._thread_identity`). The target is an agent of kind `specialist`, whose runs go one at a
time through its lane; the turn's channel is set and is not voice; the turn is not a stored
call. A resident target, the configurator, a voice turn and a stored call can neither leave an
entry nor follow one up. The identity of a follow-up is four facts, all compared exactly:

- the specialist, by role id;
- the caller, the origin's `execution_role`, else its `role`;
- the conversation as Casa itself keys the caller's, `session_registry.build_scoped_session_key(
  channel, caller, chat_id)`: a turn Casa treats as part of the caller's conversation can
  continue the specialist's side of it, and no other turn can. The key is of the chat id as
  written, so `"42"` and `42` are one conversation and `1` and `"1.0"` are two; the Telegram bot
  is not part of it, as it is not part of the caller's own conversation key;
- the clearance the specialist's memory view is served at for the turn,
  `sensitivity.clearance_for_origin(*_origin_clearance_markers(origin), channel)` — the
  effective one, so a completion notice replayed after a restart, which carries no stamped
  marker, resolves through its channel to the clearance the operator's turn had.

**The mark rides on the launch.** For a delegation that can be followed up the handler sets
`tools._conversation` around the task's creation to a `ConversationTurn` that names no binding
(`binding_ref=None`), the session it resumes (`resume`, none for a new piece of work) and its
`thread`, a `delegation_threads.ThreadKey`. The task copies that context; nothing else sets a
`thread`, so a plugin continuation and its relay turn never carry one, and the runner clears
`_conversation` at its start, so a turn nested in a delegated run is fresh. The runner writes the
entry as its run starts, right after the run is registered (`tools._run_delegated_agent`), not
when it ends: a run that failed or was stopped half-way can be followed up, since its
transcript holds what it did.

**A follow-up's run is an ordinary delegated run that resumes.** It goes through the same
`resume` path a plugin continuation uses ([`plugin-continuations.md`](plugin-continuations.md)):
its row is registered under the resumed session and the CLI is launched with `resume` and no new
session id, in the working directory the row names. Its `<delegation_context>` carries the line
`follows_up: your earlier task in this conversation`, which a continuation's does not. The rest
of its prompt is built as for any delegation — its memory view at this turn's clearance, the
result contract, the task and the context — and its lane use, permit, result and completion
notice are those of any delegation. If the CLI still cannot resume the session, the run fails
like any delegated run; Casa does not retry it in a fresh session.

**Its pad and its cost follow from the session it resumes.** A follow-up passes its brief like
any delegation that is not a continuation. What a brief does to a pad is the scratchpad's own
rule: it opens one only where the session has none at that moment (INV-PAD-007 in
[`scratchpad.md`](scratchpad.md)). An earlier run's pad went with that run unless a binding
holds its session (INV-PAD-004), so where the role has the pad a follow-up usually starts with
one that carries only its own brief. The notes of the earlier run are not promised to it: what
the specialist has is its resumed conversation. A resumed session reports its running total
cost, so `tools._run_delegated_turn` counts the total less the higher of two marks — the highest
total the session's bindings counted (`BindingStore.cost_mark`) and the one the store keeps for
the session (`ThreadStore.cost_mark`, which goes with the session's last entry) — and then
raises both to the total; a session neither store names counts its whole value. A binding a
follow-up mints therefore does not restart the count.

## Contracts & invariants

**INV-ENG-033**: A delegation whose `follow_up_to` names an earlier task it may follow up (the first one or any follow-up of it) runs in that task's SDK session, launched with `resume`, no new session id and the same working directory; a delegation without `follow_up_to`, or with an empty one, starts a fresh session.

Enforced in `tools.delegate_to_agent`, which hands the session `_follow_up_session` found to the
run as `ConversationTurn.resume`, and in `tools._run_delegated_turn`, which launches with
`resume` whenever the turn's conversation carries one. A sync and an async delegation are
followed up alike, by the id their result carries.

What it does not cover: the resume itself. The CLI can still fail to resume a transcript that is
damaged or deleted after the check, and the run then fails as any delegated run does.

**INV-ENG-034**: A `follow_up_to` that is not the exact full id of an earlier task the same caller gave the same specialist in the same conversation at the same clearance, whose transcript is still in the specialist's working directory, or that comes on voice, in a stored call or to an agent that is not a specialist, is refused as `follow_up_unavailable` with one message for every cause, before anything is launched, registered, reserved in the lane or announced and with its permit released — on voice before the voice turn is reserved and before any progress line — and a missing transcript forgets every entry of its session.

Enforced in two places. In `delegate_to_agent`, a non-empty `follow_up_to` on voice or in a
stored call is refused before the voice hand-off check and before `_prelaunch`. Every other
cause is `_follow_up_session`, the first step inside the guard that owns the concurrency permit,
after `_prelaunch` returned clean and before the lane, the delegation record or any post: an
unknown id (a prefix of a real one included), an entry whose specialist, caller, conversation or
clearance differs, a target that is not a specialist, and a session the SDK's own lookup
(`claude_agent_sdk.get_session_info`, in `specialist_cwd(cfg)`) cannot find, which also drops
that session's entries (`ThreadStore.forget_session`). The message tells the caller to delegate
again without `follow_up_to` with everything the agent needs, and says nothing about whose task
an id is. The cause is logged at INFO, without the id.

**INV-ENG-035**: Only a delegation to a specialist, from a turn whose channel is set and is not voice and that is not a stored call, leaves an entry, written as its run starts; a plugin continuation, its relay turn, a stored-call run, a voice job, a turn nested in a delegated run and a delegation to a resident leave none.

Enforced by `tools._thread_identity`, which returns no identity for any other delegation, so the
handler sets no `thread`, and by `_run_delegated_turn`, which clears `_conversation` before a
nested turn can read it.

## Failure behavior

**The earlier task cannot be continued.** One result,
`{"status": "error", "kind": "follow_up_unavailable", "message": ...}`, for every cause
(INV-ENG-034); the caller delegates afresh with a full brief. A caller that lost the id — a
resident whose own conversation was reset — is in the same place. The pre-launch refusals of
[`delegation.md`](delegation.md) (the depth cap, the ACL, the concurrency limit) come first,
except on voice and in a stored call, whose refusal comes before them.

**The store cannot be read.** A file that is not JSON, or whose entries are not a list or whose
marks are not an object, is ignored with a WARNING, and no earlier task can be followed up until
new delegations write entries again; a malformed entry or mark is skipped and the rest load. A write that fails is
logged at WARNING and the entry stays in memory only.

## Extension points

**A new path that should be followable** sets a `ConversationTurn` with a `thread` around its
task's creation the way `delegate_to_agent` does, after the same identity is computed; a path
that only resumes a session for its own reasons (a plugin continuation) names its binding and
sets no `thread`, so it leaves no entry and is not told it follows up.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/delegation_threads.py`
- `casa/rootfs/opt/casa/tools.py::_thread_identity`
- `casa/rootfs/opt/casa/tools.py::_follow_up_session`
- `casa/rootfs/opt/casa/tools.py::_follow_up_refusal`
- `casa/rootfs/opt/casa/tools.py::ConversationTurn`

**Tests**
- `tests/test_delegation_follow_up.py`
- `tests/test_delegation_threads.py`

**Related**
- [`architecture/delegation.md`](../architecture/delegation.md)
- [`architecture/plugin-continuations.md`](../architecture/plugin-continuations.md)
- [`architecture/scratchpad.md`](../architecture/scratchpad.md)
- [`architecture/memory-lifecycle.md`](../architecture/memory-lifecycle.md)
- [`architecture/persistent-state.md`](../architecture/persistent-state.md)
<!-- END SOURCEMAP -->
