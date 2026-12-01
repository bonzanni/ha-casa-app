---
last_reviewed: 2026-11-13
---

# Engagement terminal telling

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

What a terminal engagement's engager is told, and what may be claimed about it: the durable
obligation to tell the party that asked for the work — armed in the terminal write itself,
cleared only by delivery, replayed at boot. The terminal transition that wins, its
strictness and the side effects behind the flip are in
[`architecture/engagement-finalization.md`](engagement-finalization.md); how an inbound message
the engagement never took up is told is in
[`architecture/engagement-inbound-disclosure.md`](engagement-inbound-disclosure.md); what a restart
replays is in
[`architecture/engagement-failure-and-restart.md`](engagement-failure-and-restart.md).

## Mental model

**A terminal status is not proof that anyone was told, so the telling carries its own
evidence.** The engager's notification is an obligation the record keeps until a delivery
acknowledgement clears it — never the bus accepting a message, never the process merely
having tried. It fails toward telling again rather than toward silence.

## Contracts & invariants

The obligation follows the WRITER, not the record. This funnel and the launch-death reporter
reach the same registry method with the same outcome on the same kind of record, and whether
the write announces is the caller's to say — the funnel does, for every outcome but the completed one of a quiet
scheduled run that never interacted with the operator — decided inside the transition, from the
record's stamp as it commits ([`background-job-quiet-runs.md`](background-job-quiet-runs.md)); the reporter does when its
caller tells on a win, as the cancellation owner and the stop's inline report do, while a
transition that loses writes nothing and so arms nothing — so no predicate over a record could
tell them apart, and an armed bit is never read as permission to send, and each caller that announces opts in
explicitly while every other terminal writer is correct by default. The boot replay, the
funnel and the cancellation owner send through one envelope builder
([`architecture/engagement-launch-detach.md`](engagement-launch-detach.md)); only the routing is
shared, each caller's payload is its own. Arming it inside the transition rather than after it is the whole safety property:
one durable write carries both facts, so there is no window in which the outcome is committed
and nobody owes the telling. The strict rollback restores it with the rest of the snapshot,
because a transition that did not reach disk announced nothing.

Clearing it is deliberately harder than sending it. `bus.notify` reports only that a message
was ACCEPTED onto a queue: an unregistered target role is dropped with no exception and no log
line, an enqueued message dies with the process at shutdown, and a dispatched turn can still
fail to reach the transport. None of those is a telling. The discharge is the same
delivery-acknowledgement seam every durable announcement uses, and it is deliberately
generous in the retain direction — a turn that reported a generic failure rather than the
engagement's news leaves the obligation owed, and so does an acknowledgement that itself
raises. The cost of not clearing is one duplicate; the cost of clearing early is silence. A
resident that reads the notice and answers with a clean `<silent/>` has told it all there
was to tell, and that answer clears it through the same seam, on exactly the conditions
[`delegation-announcements.md`](delegation-announcements.md) states for a delegation's
notice (#1079).

One telling is settled before any notice exists. A job its host specialist started for someone
else is first handed to that specialist ([`specialist-job-start.md`](specialist-job-start.md));
the obligation stays owed through that turn, and its answer becomes the notice, acknowledged on
delivery as above. When that turn closes with exactly `<silent/>` — more work is coming back to
the specialist, whose own end will be told — the funnel acknowledges the obligation itself and
sends nothing. A turn that fails sends the job's own result, still owed until delivered.

A replayed notice is marked as one by the boot owner alone, never by the envelope builder it
shares with the live paths, so a live outcome never reads as a replay. The mark and the
record's completion time give the resident the same statement a replayed delegation outcome
gets ([`delegation-announcements.md`](delegation-announcements.md), INV-JOB-016): an earlier
outcome reached before a Casa restart, whose announcement was never confirmed, told as such
and not as something that just happened, with when Casa recorded it and roughly how long ago.
The time is carried exactly as the tombstone holds it; one that is missing or is not a usable
number is stated as unknown, never replaced by another clock and never allowed to stop the
notice becoming a prompt. Retention reads the same value almost the same way: a terminal
record whose time is not a finite number has no known age, so it is kept rather than aged
out, and no recorded time can make a tombstone write fail. The one difference is a number
beyond the range of dates but within floating-point range, which the notice states as unknown
and retention compares with its cutoff as the number it is.

The statement is true of every record the replay reaches, because the replay reaches only
what the previous process left owed. The owed records are captured when the registry is
loaded — before the internal socket, the channels or the resident loops can finalize
anything — and each is told only if it still owes when the walk reaches it. An engagement
that ends in this process before the replay runs was told live and is not replayed; if that
live notice is never delivered, its obligation is still on disk and the next boot replays
it. A hand-edited row that owed a telling without being terminal, and whose status changed
during this boot, is likewise left to the next boot.

**The notice answers the request that asked for the work.** The one envelope builder
(`tools.send_engagement_outcome`) puts a reply target in the notice's context
(`tools.reply_target`): the origin's `_reply_to`, else the operator's own message that started
it (`_tg_request`, stamped at Telegram ingress), as the reserved `_reply_to`. The narration
turn keeps that key and is told, in Casa's note `agent.REPLY_OPENING_NOTE`, to open its answer
with "Done.", "Stopped." or "Couldn't finish:" and why; the channel sends the answer's first
message as a reply to that message when it is the sending bot's own in the chat being
answered, and plain otherwise ([`telegram-bots.md`](telegram-bots.md)). That answer is the one
message a job's end leaves ([`background-job-direct-chat.md`](background-job-direct-chat.md)).
An outcome with no stored request — a scheduled run's — carries no target and no note, and a
launch whose outcome could not be recorded (the job is still open) carries no note either.

## Failure behavior

What fails after the transition — driver teardown, the journal's settlement —
and how the notification stopped being among the best-effort losses are stated as failure rows
in [`architecture/engagement-finalization.md`](engagement-finalization.md); the invariant above
is what those rows point at.

## Extension points

**A new terminal writer that announces an outcome** must arm the obligation explicitly in
its own terminal write, as the finalization funnel does; the obligation follows the writer,
not the record, and no predicate over a record can infer it.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/engagement_registry.py::EngagementRegistry.try_transition_terminal`
- `casa/rootfs/opt/casa/engagement_registry.py::EngagementRegistry.records_owing_terminal_notification`
- `casa/rootfs/opt/casa/engagement_registry.py::EngagementRegistry.records_owed_at_load`
- `casa/rootfs/opt/casa/engagement_registry.py::_usable_time`
- `casa/rootfs/opt/casa/engagement_registry.py::EngagementRegistry.ack_terminal_notification`

**Related**
- [`architecture/engagement-finalization.md`](../architecture/engagement-finalization.md)
- [`architecture/engagement-completion-gate.md`](../architecture/engagement-completion-gate.md)
- [`architecture/engagement-inbound-disclosure.md`](../architecture/engagement-inbound-disclosure.md)
- [`architecture/engagement-failure-and-restart.md`](../architecture/engagement-failure-and-restart.md)
- [`architecture/engagements.md`](../architecture/engagements.md)
<!-- END SOURCEMAP -->
