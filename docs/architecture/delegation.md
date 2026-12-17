---
last_reviewed: 2026-12-01
---

# Delegation

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

How one agent addresses and launches another: the delegation ACL and its alias resolution,
the `<delegates>` block, the delegation depth cap, the concurrency limit on delegations in
flight, and the processes a delegated run leaves. A follow-up to an earlier delegation
(`follow_up_to`) is [`delegation-follow-ups.md`](delegation-follow-ups.md). Work an agent
carries on by itself is a helper of its own main session, not a delegation:
[`role-trees.md`](role-trees.md). How long a delegated run's transcript is kept is
INV-ENG-028, in [`memory-lifecycle.md`](memory-lifecycle.md).

## Mental model

**A delegation runs and returns.** It is a task handed to a specialist that runs and
returns — ephemeral, `sync` or `async` — and so is a delegation to the configurator, which
always runs `async` ([`configurator.md`](configurator.md)). The retired `mode='interactive'` is refused
(`interactive_retired`) before any gate, with a message naming a `sync` delegation whose
answer the resident tells the person in her own words, after which the person carries on by
writing to her.

**A delegated specialist's system prompt is its role prompt plus one line of Casa's.** The runner
appends a sentence telling it about its [scratchpad](scratchpad.md), so every specialist knows with
no plugin or role change, and a turn that is not a continuation opens that pad with its brief, the
task and the operator's words (INV-PAD-007); a stored call, or a role that disallows the tool, has neither that line
nor the tool (INV-PAD-005).

**A hand-off has no line of Casa's own.** When the operator's turn hands work on, Casa posts
nothing in that chat to record it; what the person hears comes from the assistant. A `sync`
result's answer is the reply, which the assistant tells the person herself, in her own words
(only, when the delegate closed its turn with `<silent/>`, Casa's note that it has nothing for
the person, and, when the length cap cut the result text, the delegate's closing message
beside it as `closing_message`: [`delegate-closing-message.md`](delegate-closing-message.md)).
An `async` delegation's `pending` result carries no note, and a `sync` delegation that outlives
its 60-second wait and goes `pending` carries only the plain one ("Delegation continues in
background; you will receive a NOTIFICATION when complete."), so the assistant's own rule for
pending work applies: one short holding line such as "Alex is on it." A task shown in
the delegate's own chat is the exception: either `pending` result carries `own_chat_note`
(`OWN_CHAT_PENDING_NOTE`, [`own-voice.md`](own-voice.md)), and no holding line is owed.
A turn started through `/invoke` is the other exception: its caller reads that turn's one
reply and nothing after it, so either `pending` result carries `INVOKE_PENDING_NOTE` as its
one note, in place of the plain one and of `own_chat_note`: it says no later answer reaches
the caller through that request and asks the assistant to say so in her reply.

**Two limits bound delegations.** The *depth cap* stops delegation from chaining: an agent
reached through delegation cannot call the delegation tool again. The *concurrency limit*
(`specialist_limits.SpecialistLimiter`) bounds fan-out: at most `specialist_max_concurrency`
(default 2) delegations in flight across the whole fleet, and one per calling session and
target. A launch that finds either full gets the typed `busy` result from the pre-launch
check, before the agent's lane is asked, so it creates no task and posts no start line; the
permit is released once, when the delegation's task ends.

**The caller's own declarations are the whole ACL.** A delegation target resolves only
within the caller's declared delegates, by role id first and display name second, and every
`<delegates>` block is rendered from the same live map the ACL resolves against. In a role's
main the block lists only the delegates it cannot write to; the others are colleagues, asked
by message ([`role-trees.md`](role-trees.md)).

**Every delegation to a specialist or the configurator is one use of that agent's lane.**
The lane ([`agent-lane.md`](agent-lane.md)) is the agent's alone, shared with its taps, its continuations and every
other delegation to it from any chat or bot; the place in its queue is reserved before any task
exists (sync, degraded or async alike — an async launch still returns `pending` at once while
its task waits). A full queue is the tool's typed `busy` result with no task, and a faulted
agent — one a stored-call turn's processes could not be confirmed to have left, or one whose
earlier use's run is still unwinding past its teardown bound — is the typed `agent_faulted`
result ("Finance is out of service until Casa restarts."), refused before any queue place and
for sync, degraded and async alike. The faulted agent is
[`stored-call-termination.md`](stored-call-termination.md). A delegation without
`follow_up_to` runs in a fresh session and carries only the caller's brief and context: no
earlier exchange with the specialist rides along, so the brief carries what the specialist
needs to know. One with `follow_up_to` names an earlier task the same caller gave the same
specialist in the same conversation, and runs in that task's session, so the specialist still
has its earlier work and the brief carries only what is new
([`delegation-follow-ups.md`](delegation-follow-ups.md)).

**A delegation is a task, and an agent with its own chat shows it there.** Its launcher stamps
its executor, its delivery and its requester once, at its birth (voice delegations excepted:
their result is spoken). When the target's own chat is open at that moment, the task's post
index and input open first, a silent start post "Ellen asked:" quoting the brief as written is
posted in the target's chat — none for a task born on a Casa-started plugin setup or erase turn —
the message the target closed its turn with is posted there when it ends, as a reply to that
post (nothing when that is silence), and the resident still gets the bounded result, with notes that name that chat;
replies to those posts reach the running task, and what the operator wrote into it reaches
the resident with the result. A target with no open chat posts
nothing and its surfaces are refused ([`own-voice.md`](own-voice.md)). A file the operator sends replying to one of its posts
goes into the running task; its route is [`inbound-files.md`](inbound-files.md).

**A brief is text stored for a later turn to narrate, and its disclosure resolves at
launch.** Every `delegate_to_agent` launch — synchronous ones included, since a synchronous
wait degrades to pending — resolves the launching turn's obligation against the brief now (`_launch_note`): when the launcher's file obligation is undischarged and holds a file `Read` can open, the record's origin carries the resolved note as the plain string
`_inherited_note`, which survives persistence where the live scope does not, and the pending
result reports it as `casa_note` on either arm — async, or a synchronous wait that degraded. The
child does not run under the parent's live scope: the launch binds the task's context to a
frozen copy of the launcher's entry snapshot carrying `TurnScope.for_child` — the launcher's
identity and markers plus the launch-time note, and — for a synchronous delegate only — the
launcher's own list of what was committed to the operator, so its unconfirmed send keeps a
narrating launcher's announcement owed (#1079, INV-JOB-010) — around `create_task`, the same pattern as
the delegation quota key, so the pooled holder's next-turn rewrite cannot reach it and a
parent `Read` after launch cannot un-annotate a brief written unread (INV-OUT-004). The
synthesized completion turn carries `_inherited_note` from the delegation's record, so the
narration carries the line whatever the resident writes
([`output-boundary.md`](output-boundary.md)).

**What a synchronous child left of the operator's approvals reaches its launcher by
delegation id (#1207).** The child's view never shares the launcher's approval records —
the child's call ids never appear in the launcher's stream. The delegated runner publishes on
its view the grants its run left waiting on the operator (only calls whose result it folded,
and whatever way the run ended), and once the sync wait returns the finished task, before
any result is returned, the handler copies every grant the child's hook consumed and then
those waiting grants onto the launcher's scope under the delegation id. The launcher's turn
reads them at the delegate call's result, by the delegation id it names — or, at a result it
cannot read (one the CLI rewrote for size, an interrupted call's text), every record not
already on its scope when the turn's current attempt began, #1274
([`output-scope-properties.md`](output-scope-properties.md)); the result itself is unchanged.
A wait that degraded to pending and an async delegation copy nothing.

## Contracts & invariants

**INV-ENG-004**: An agent reached through delegation cannot delegate onward.

Enforced in the pre-launch check for the delegation tool against the delegation depth the
turn's origin carries (`_effective_delegation_depth`, zero when it carries none), stamped
when a delegated child's origin is built.

What it does not cover: agent-created work in general. The guarantee is "delegated work
cannot chain the delegation tool", not "agent-created work cannot exist".

**INV-ENG-006**: Accepting a delegate's display name never widens the delegation ACL.

The delegation tool accepts either a delegate's role id or its persona display name, because
Casa advertises both to the model. The block renders each entry as `role (Display Name)`,
collapsing to the bare role when no distinct persona name exists — role first, because that
is what the tool is keyed on; rendering the persona first is what taught the model to
address delegates by a name the ACL then refused. The display name stays as the
parenthetical so the model can still map "ask Tina to…" onto a role.

Resolution is scoped: the candidate set is the *caller's own* declared delegates, so every
value it can produce is already inside the ACL.
An exact role id is matched first, so a delegate whose display name happens to be another
delegate's role id cannot shadow it. A name matching two declared delegates is refused with
its own kind rather than resolved to either.

The name is canonicalized **before the voice-handoff decision**, not only inside the ACL.
That decision runs first of all — before any await, so a live voice turn reserves
foreground ownership before work can race ahead — and applies its own exact-role-id test.
A display name reaching it unresolved would read as "not declared", skip the handoff, and
then be accepted by the ACL, running the delegation on the ordinary sync path under the
voice budget: the Concierge policy silently bypassed. The pre-handoff pass is deliberately
silent and total — it rewrites only a name it can resolve to exactly one declared role, and
every denial stays the ACL's to emit, in the established gate order.

What it does not cover: this says nothing about *global* name uniqueness. The ACL resolves
a display name only among the caller's declared delegates, and refuses one that two of them
share. Nothing prevents two agents elsewhere in a deployment from sharing a display name;
it only stops mattering at this gate.

**INV-ENG-007**: Every `<delegates>` block Casa builds names delegates as the ACL then resolves them.

The two used to come from objects with different lifetimes. `AgentRegistry` is immutable
and a live agent keeps the instance it was constructed with — deliberately, so that
rebinding the runtime's registry cannot reach a running agent — while the delegation role
map is rebuilt on every reload path. Reloading a single role therefore refreshed what
resolution accepted and left every *other* agent rendering its boot-time snapshot: rename a
persona and the assistant went on offering a name the ACL had stopped recognising.

Prompt building now reads the live role map at point of use, so the block, the caller
identity a specialist is handed, and the ACL's alias resolution share one source. Membership
follows: a delegate the map dropped is not advertised, and one added since the caller was
built is. The construction-time registry survives only as fallback for a process where the
tools module was never initialized — so the live directory reports that state as *absent*
rather than empty, and "nobody is dispatchable" is never mistaken for "nothing is wired
yet".

Reading it at build time is only half of it. Options are assembled on a **cold** pool
connect; a warm client is reused without rebuilding them, and a per-role reload closes only
the reloaded role's own pool. So the reload paths additionally drop the warm clients of
agents whose block would now render differently — what carries a rename into a conversation
already in progress. The drop is scoped by an actual diff of the directory (a cold reconnect
costs seconds and a fresh prompt-cache prefix), and *scheduled*, never awaited, since a
reload runs inside a caller's own turn and the invalidation waits on that turn's lock.
Every reload scope that commits an agent config does this, including the policy cascade —
which swaps every role without any per-role reload requested, reached by a config-sync run
*after* its own agents sweep. The same refresh closes the main of every agent whose
colleagues now read differently, with or without a name change
([`role-trees.md`](role-trees.md)).

What it does not cover, and the boundary is the word *builds*: a block is a snapshot taken
when assembled, and the model calls the tool later. A reload landing in between degrades the
alias to the ordinary undeclared refusal, enumerating the current delegates; the next turn
is consistent again. Two further gaps predate this rule: concurrent per-role reloads can
publish a briefly partial role map, since the specialist registry is cleared and refilled in
place off-loop while another reload snapshots it; and *tier* lookups still read a boot-time
registry global no reload refreshes.

**INV-ENG-024**: A delegated run that the wall-clock ceiling ends, or that is cancelled from outside, leaves no proven descendant of its CLI running once the runner has raised — a process a plugin server started after the session began included — and a process it cannot confirm gone is logged at ERROR with the role and the pids.

Every delegation, and every run Casa carries on for the configurator, goes through `_run_delegated_agent_bounded`, which owns a
`pinned_run.ProcessTree` for the run, the same process owner a stored-call tap's `PinnedRun`
is ([`stored-call-termination.md`](stored-call-termination.md)). The run pins its CLI by pidfd, and
the descendants it finds with their parent chain validated, the moment its session exists;
a run ended while its client is still starting is pinned from the transport's process when
its termination begins.
Before the run is cancelled the tree is walked again while the CLI still lives, because the
SDK's close signals the CLI only: its servers then see end-of-file and exit, and a helper a
server started is reparented to init where no later walk can find it. After the run's own
teardown — bounded exactly as before — the tree is walked once more, the CLI is sent SIGTERM
and then SIGKILL if it is still there, every proven descendant SIGKILL, all through the
pinned fds, and every exit is confirmed by pidfd readability under one deadline. That
cleanup is its own task: a second cancel of the runner is absorbed and never interrupts it,
and a caller that stops waiting leaves it running to its end.

What it does not cover: a run that ends normally, whose servers' background helpers are not
walked; the timing windows around the walks and a helper that leaves the process tree
(`setsid`, a double fork), which [`stored-call-termination.md`](stored-call-termination.md) states
for taps; and an unconfirmed run, which is logged but neither faults the agent nor changes
the delegation's outcome.

## Failure behavior

**A delegation names a target the caller does not declare.** Refused before any lookup, so
the refusal cannot distinguish an agent that exists from one that does not. The payload
enumerates the caller's *own* declared delegates as role/name pairs, filtered against the
role map target resolution itself reads — so an advertised role resolves, and a declared
delegate that is disabled or removed is excluded rather than offered as a retry that would
fail as unknown at the next gate. Naming them discloses nothing the caller does not
already hold: these are its own declarations. Its role/name pairs match that caller's
rendered `<delegates>` block, because both are built from the same live role map
(INV-ENG-007). The refusal is logged with the caller role and the target collapsed to
`<other>` when unregistered; it moves **no per-role telemetry counter**, because the target
is caller-supplied and the check runs before authorization.

**A delegation names something that matches two declared delegates.** Refused with a
distinct kind that lists the candidate roles, rather than picking one (INV-ENG-006).

**A delegation names an earlier task it cannot follow up.** Refused as
`follow_up_unavailable`, with one message for every cause, before any lane place, record or
post ([`delegation-follow-ups.md`](delegation-follow-ups.md)).

**A delegation arrives at the concurrency limit.** Refused as `busy` before any launch side
effect; the message asks to try again shortly.

**A required plugin is withheld because its environment is unresolved.** The refusal names
the cause, not only the absence: the payload carries per-plugin entries with the unresolved
variable names and the remediation. Causes that record no reason — a plugin not assigned to
the target, an invalid registry — still deny, with the reason list present and empty.

Read the trust boundary carefully. Environment *values* are never read — only the names a
plugin's own `.mcp.json` references, and whether each resolves. But those names are
**manifest-controlled content** shown to the model, not only to the operator log. The
extractor accepts any `[A-Z_][A-Z0-9_]*`, so a hostile artifact can park an
uppercase-alphanumeric literal there — an AWS access key id is exactly that shape —
indistinguishable from a genuine variable name. So the guarantee is "no environment value",
not "no secret": exposure is bounded by a cap on how many names one denial reports and how
long each may be, with over-long tokens dropped rather than truncated — a truncated
credential is still a credential prefix.

## Extension points

**A new delegation launch path** goes through `_prelaunch`, so the depth cap, the ACL and the
concurrency permit all apply before any launch side effect, and hands the permit to the task
whose end releases it.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/tools.py::delegate_to_agent`
- `casa/rootfs/opt/casa/tools.py::_prelaunch`
- `casa/rootfs/opt/casa/tools.py::_effective_delegation_depth`
- `casa/rootfs/opt/casa/tools.py::_reap_bounded_tree`
- `casa/rootfs/opt/casa/pinned_run.py::ProcessTree`
- `casa/rootfs/opt/casa/specialist_limits.py::SpecialistLimiter`

**Tests**
- `tests/test_delegate_to_agent.py`
- `tests/test_delegate_to_agent_interactive.py`
- `tests/test_bounded_run_processes.py`
- `tests/test_delegation_acl.py`
- `tests/test_delegates_block_live_names.py`

**Related**
- [`architecture/agent-taxonomy.md`](../architecture/agent-taxonomy.md)
<!-- END SOURCEMAP -->
