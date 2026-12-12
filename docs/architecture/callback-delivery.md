---
last_reviewed: 2026-12-11
---

# Callback delivery

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

The delivery half of the authorization-callback facility: the on-disk spool a provider's
result is deposited into, the per-flow attempt ledger and its ack protocol, the consumer
verbs (`mint`, `collect`, `ack`), and the worker that redelivers a nudge until receipt.
The public `GET /callback/<name>` endpoint, the consent that opens a route, the
reconciler that routes it, and the validated redirect base URL are
[`architecture/callbacks.md`](callbacks.md). It does not cover what the collecting turn
then does with the code.

## Mental model

**The spool is a same-uid, mtime-clocked, publish-once protocol.** Every plugin process runs as
root in one container, so the spool is not an inter-plugin security boundary; its guarantees are
against *itself* racing, crashing, or a swapped symlink. A pending file's mtime is its mint time
and survives the claiming rename; each TTL runs off its own file's mtime. Publication is always
a `link(2)` of an already-complete inode whose `EEXIST` is the atomic arbiter — the claim has
exactly one winner however many processes race, and a replayed redirect can never rewrite a
result. A claim also pins the *identity* of the plugin's spool directory: each carries a random
`.dir-id` token minted at creation, and discard/publish refuse when the token no longer matches
the one captured at claim time, so a removal + reinstall mid-flow fails closed. The token
carries that rather than the `(st_dev, st_ino)` pair, which a filesystem may recycle straight
back to the recreated directory.

**One record per flow, facing both ways, and derived from the artifacts.** Beside `pending/`,
`results/` and `.claims/`, each plugin's spool carries `attempts/<state_hash>.json` — a small,
credential-free record casa writes for every minted state it observes. It is at once casa's
durable ledger and the consumer's read surface: a plugin process that died mid-flow lists
`attempts/` in its next life and learns what happened. Status walks
`awaiting_redirect → result_ready → done`, and a `done` record carries exactly one outcome —
`collected`, `expired`, `expired_unread`, `publish_failed` or `evicted`. It is never a second
source of truth: the artifacts are authoritative and every pass
re-derives the record from them, so a terminal record beside a live artifact of its hash gets
rewritten open, a `result_ready` record whose flow rewound to a live pending goes back to
`awaiting_redirect`, and an unreadable record is rebuilt from whatever survives — or retired as
an anomaly when nothing does.

**Three consumer verbs, each an atomic rename or link.** The spool lock serializes *casa*
only — every consumer is an independent filesystem actor — so each consumer-visible transition
is an operation whose loser is detectable: `mint` (publish-once `link(2)`), *collect* (rename
`results/<h>.json` → `.collect-<h>-<uuid>`, read after the rename), and *ack* (rename
`attempts/<h>.json` → `.ack-<h>`, or, when casa has no attempt for the state yet, create the
`.ack-<h>` token empty; then unlink the state's `pending/<h>.json` and probe what remains).
True: the link is closed and nothing of the state remains at ack's probes, durably. False:
closure could not be confirmed; the consumer acks again (a claim or a result still present is
one possible reason, an I/O failure another, possibly before the token exists). Ack never
raises on I/O. A claim that observes the state's `attempts/.ack-<h>` token, or cannot
rule it out, loses like every other refusal; a claim already past that check can still win.
These answers rest on one
fact of the deployment: casa-core is the spool's one owner, and the spool lock serializes its
claim, publish and passes, so they never interleave. An ENOENT where casa expected a file reads
as the consumer's move, and casa converges rather than mislabelling the flow. `mint` also carries the consumer's
own context — it writes `{"v": 2, "meta": <any JSON value>}`, an opaque blob casa stores, echoes
into the result and attempt records, and never interprets, so a successor process can recognize
its own flow across lives — together with the mint clock as `minted_ts` (the pending file's
mtime, preserved through the claim). `{"v": 1}` still mints, with a null `meta`. Bearer material
does not belong in `meta`, and whatever goes in inherits the attempt's retention.

Who owns each name in a plugin's spool (every dot-prefixed entry at the spool *root* is
reserved — excluded from plugin enumeration, sweep and orphan GC alike, which is what the
removal ledger relies on):

| Path | Created by | Mutated by | Deleted by |
|---|---|---|---|
| `pending/<h>.json` | consumer (`mint`) | nobody | casa (claim, sweep, ack-teardown), consumer (ack) |
| `.claims/<h>` | casa | casa | casa |
| `results/<h>.json` | casa (publish-once) | nobody | consumer (rename) or casa (sweep, ack-teardown) |
| `results/.collect-<h>-<uuid>` | consumer (rename) | nobody | casa only — ack-teardown or aged/capped sweep |
| `attempts/<h>.json` | casa | casa | consumer (ack rename) or casa (age-out, cap, ack) |
| `attempts/.ack-<h>` | consumer (ack: rename, or created empty with no attempt) | nobody | casa, after every artifact is a confirmed ENOENT |
| `.removals/<plugin>-<uuid>.json` | casa | casa | casa (pruned after the note; never age-pruned while un-noted) |
| `ready.json`, `.index/*` | casa | casa | casa |

## Contracts & invariants

**INV-CB-002**: A pending state is consumed at most once — the claim-by-rename is the consumption point — and a replayed redirect never rewrites or duplicates a result.

Enforced in the spool: a claim renames `pending/<hash>` into `.claims/` and a result is
`link(2)`-published, so a second arrival for the same state finds no pending to claim and a
result that already exists, and mutates neither — under concurrent threads and processes alike.

What it does not cover: it bounds duplication *inside the spool*. A consumer that collects a
result and then acts non-idempotently owns that idempotency itself.

**INV-CB-007**: Every minted state a casa pass observes ends in exactly one of two ways — a consumer ack, or one terminal outcome written durably before the flow's last credential-bearing artifact is deleted and retained until that ack or the attempt retention bound.

Enforced by making every flow-retiring deletion write-ahead — a pending or result aged out or
evicted, an aged `.collect-*` hold, a stale claim dropped by recovery, a hash-named anomaly.
Each writes its outcome to the attempt file first, with a strict fsync of file and directory,
and a fsync that does not confirm *skips the deletion* that pass, so a power loss can never
take credential and record together. Publish records synchronously rather than by a deferred
kick: a staging or link failure writes `done/publish_failed` before `publish_result` returns,
and only that proven-durable record authorizes the handler to discard the claim — an unrecorded
failure leaves the claim for recovery. Moving a live flow between artifact classes (pending to
claim, claim to result) is a custody transfer needing no record. An ack supersedes the record
entirely: consuming an `attempts/.ack-<h>` token retires every artifact of the hash and deletes
the token strictly last, once each is a confirmed ENOENT.

What it does not cover: plugin removal is the documented exception — per-flow files die with the
plugin, and the abort's record is the strict-durable `.removals` entry written before the purge.
Labels are coarse where casa cannot attribute more precisely: `expired` for anything recovery
cannot distinguish, `expired_unread, claimed: true` for a consumer that renamed a result but
died before its own commit point. The union a removal counts is check-then-act against a
same-uid FD holder POSIX gives no way to exclude — such a mint lands in an already-unrouted
plugin, so only its abort notice is lost. A disk fault
taking the outcome write itself leaves no record at all.


**INV-CB-008**: The delivery nudge re-fires on a durable schedule until receipt — the attempt leaving `result_ready` — or until the budget of six accepted dispatches is spent, whichever comes first, and a spent budget raises exactly one operator note.

Enforced by a worker that selects from the attempt ledger rather than from a dispatch mark, so
"the bus accepted a turn" is not terminal. Bus acceptance advances `next_nudge_ts` through the
result-phase offsets (0, +60 s, +3 min, +8 min from the
result inode's mtime, its durable publish time) and afterwards the outcome-phase offsets
(+30 min, +2 h from `ended_ts`), spending one budget unit each time; it never ends delivery by
itself. A pass that exhausts its in-pass retries without an accept spends no budget and defers
on an escalating capped delay, so an unavailable bus yields a bounded cadence, not a spin.
Schedule and `noted` flag live in the attempt file, so a restart resumes rather than re-spams,
and the worker waits on a timeout derived from the nearest due entry — the request-path `kick`
is an optimization, not the source of work. A `collected` attempt never nudges.

The note itself is **notify-then-mark**, on its own pass-scoped scan rather than inline in the
accept: every attempt whose budget is spent and whose `noted` flag is still false is selected —
a predicate deliberately separate from the nudge selector, which excludes exactly those records,
and deliberately blind to the outcome that ended the attempt — and the operator send is awaited
DIRECTLY, so a raise is observed rather than swallowed. Only a confirmed send flips `noted`, and
until it does the note stays owed and every later pass retries it. That matters because the
operator seam raises by design whenever the Telegram channel is absent or not ready, and the
worker's first pass runs before the channels start: the one window in which the note was most
likely to fail was, until then, the window in which it was silently discarded. In that window
the seam's not-ready raise is a designed retry, logged at INFO rather than as an error
(INV-CB-011). A send whose
durable mark then fails is remembered in memory for the process's life, so later passes retry
the mark alone and never resend.

What it does not cover: acceptance is still the per-dispatch mark, so a crash between it and the
ledger write costs one duplicate nudge — collection is idempotent for the consumer by contract.
The budget bounds delivery attempts, not success: an attempt whose consumer never runs spends
its six dispatches, draws the note, then rests as a terminal unacked record until the retention
bound. Where no assigned role resolves, the nudge stays due and the operator is noted once per
streak. The note's own count is exact on the ordinary path and errs toward repetition, never
silence, at three named edges: a crash or a re-wiring between a confirmed send and its durable
mark, which loses the in-memory record of the send and repeats it once; a transport that
delivers and then raises, which is indistinguishable from one that did not; and a re-derivation
that contradicts the record, which resets `noted` with the rest of the worker's bookkeeping. A
repeated note names the same handle, and two notes for one handle are one flow, not two. The
retry is bounded by the attempt file it belongs to rather than by a timer of its own: the
seven-day retention, the `MAX_ATTEMPTS` cap and the consumer's ack each retire an owed note with
its record, so an operator channel down for longer than the record lives never receives it.
Nothing is retried for a note lost before this behaviour existed — the flag cannot say which
`noted` records were delivered.

**INV-CB-009**: The consumer's `meta` is size-capped, stored and echoed value-preserving, never interpreted, and never reaches a log surface.

Enforced by an envelope parser that is total and fail-closed: a read bounded at 4 KiB plus one
byte, a UTF-8 JSON object with no non-finite number anywhere in it, a version in `{1, 2}`,
unknown keys dropped and never copied. Any defect yields a null `meta` rather than a refusal —
by the time casa looks the state is already consumed, so refusing buys nothing. The value is
parsed once and re-serialized in the one canonical byte form into the result and attempt records
(value-preserving, not byte-verbatim); nothing downstream walks it, so a deeply nested blob
cannot become a recursion fault. Parse diagnostics log an error class only, with no `exc_info`
that could render the value, and worker, sweep and removal diagnostics carry a plugin name, a
reason enum and an errno — never a hash, state, query, `meta` or raw `OSError`, whose text names
the entry it failed on. The one hash casa composes for a human is the flow *handle* in the nudge
text, which is not a log line — INV-CB-006's discipline extended to the attempt surface.
The result-phase nudge says, as the terminal one does, that it is a casa system notice and not
a message from the operator, and that the handle is casa's non-secret name for the flow, not a
credential: unframed, it read as something the operator pasted, and the assistant refused to
carry the handle in a delegation brief. A specialist-target nudge reaches the assistant through
`plugin_dispatch.compose`, whose courier wrap is marked as a casa notice and names
`mode='sync'`.
One thing comes before that order: when an agent's capability delivered the plugin's latest
unexpired sign-in link (`callback_owner.operation_for`, memory-only, bounded by the link's
life), the nudge answers that agent's operation — it goes to that agent while the entry still
targets it, born on the bot of the chat the link was delivered in
([`own-voice.md`](own-voice.md)); with no such link, the entry's own order.
An accepted nudge dispatch emits exactly one INFO record naming the plugin, the phase
(`result` or `outcome`), the outcome enum and the target role, and never the handle. It is
emitted inside the branch that spends the budget unit, before the ledger write, so the count of
those records is INV-CB-008's accepted-dispatch count: a pass whose dispatches were all
rejected logs none, and a crash between the accept and the ledger write logs the one duplicate
that invariant already admits.

What it does not cover: casa cannot inspect an opaque value, so "no bearer material in `meta`"
is a consumer obligation, not enforced.

**INV-CB-011**: An operator note the worker attempts while the Telegram channel is not ready, before the channels have finished starting, is logged at INFO without a traceback, and an owed exhaustion or removal note stays owed; every other failed note keeps an ERROR with its traceback.

Enforced by type: `operator_notify` raises `OperatorNotifyBeforeStart`, a `RuntimeError`
subclass, for a not-ready channel only until `ChannelManager.start_all` has returned. The
exhaustion, removal and advisory note sites catch it before their broad handler and keep the
same control flow: the exhaustion and removal notes stay un-noted with no mark call, and the advisory note is not retried, as before. A later pass
sends the owed note; the five-minute `callback_spool_recovery` job kicks the worker if nothing
else does.

What it does not cover: "started" is not "ready". A first bring-up that failed transiently
returns from `start_all` not ready, and its notes keep ERROR — the report a channel that never
becomes ready gets, beside the channel's own bring-up ERROR.

**INV-CB-012**: A claim that observes a consumer's ack token for its state, or cannot establish that there is none, is refused — including a claim of a pending that recovery restored; `ack` returns True only when the state's pending, claim, claim temp and published result are each confirmed absent, durably, returns False on any I/O failure rather than raising, and after it returns True no claim of the state succeeds and no result of it is published.

Enforced on both sides, in this order. `ack` (1) writes its token and fsyncs `attempts/`
strictly, (2) unlinks the pending and fsyncs `pending/` strictly, also when the pending is
already gone, so a retry witnesses an earlier unlink (only a missing `pending/` skips this
step), and (3) probes `.claims/<h>`, the claim temp, `results/<h>.json` and `pending/<h>.json`
in that order, each with a presence read that never takes an error for absence, and makes a
confirmed absence in `.claims/` and in `results/` durable with a strict fsync of that
directory, so a publisher's best-effort claim removal or a consumer's collect racing the probe
cannot come undone in a power loss. Any I/O failure in these steps — the token, the removal,
a probe or a strict fsync — answers False: ack again; it may come before the token exists. `CallbackSpool.claim`, under the
spool lock, (a) refuses the state when `attempts/.ack-<h>` is present or unreadable (a missing
`attempts/` rules a token out) and then (b) links the pending into `.claims/`. A claim whose
check (a) runs after step 1 is refused. A claim whose check ran before step 1 can still win by
linking the pending before step 2 unlinks it; ack then answers from what remains of it at step
3. A claim that has not linked by step 2 finds no pending and fails. A claim that exists at
step 3 is therefore seen, or it has already left `.claims/` published or torn down; a publish
runs only from a live claim and keeps it until its last step, holding the lock the passes
take, so nothing follows a claim seen absent. A pending recovery restores behind the claim probe stays
unclaimable and is seen by the pending probe. The refusal is the same neutral loss as every
other (INV-CB-005); nothing is unlinked on the request path, and the token's teardown retires
the pending on the next pass.

What it does not cover: a claim already past the token check, which can still win; a result some process of the plugin
already collected — its `.collect-*` hold is not probed, as the spool cannot recall it; a second
process running spool passes or publishing over the same root (casa runs one, and the in-flight
guard of ack consumption relies on the same fact); and a plugin spool directory with no
`attempts/`, where ack cannot leave a token, which exists only before the first reconcile or
pass after an upgrade.

## Failure behavior

**A consumer's ack cannot confirm the link is closed.** It returns False, and the consumer
acks again. A False from an I/O failure may come before the token exists. Once the token
stands, the first attempts pass that finds no live claim of the state attempts the teardown
(the `callback_spool_recovery` job runs every five minutes) and keeps the token for a later
pass when it ends without confirming a durable teardown (a removal retried within the pass may
still succeed); a result still present until then can be
collected. Acking again returns True once nothing of the state remains at the probes
(INV-CB-012).

**A result write fails.** `done/publish_failed` is recorded before `publish_result` returns, and
only that proven-durable record authorizes discarding the claim, which keeps the state consumed
(single-use); a failure that could not be recorded leaves the claim, and recovery restores the
flow to `pending/`. No partial result is published, and the response is still the neutral
redirect (INV-CB-002, INV-CB-005, INV-CB-007).

**A published result is never collected.** It is deleted at `RESULT_TTL_S` — 900 s, past the
life of an authorization code at its provider — but not silently: the sweep records
`done/expired_unread` on the attempt first, and that record outlives the credential until the
consumer acks it or the seven-day retention bound — so a plugin that only runs tomorrow still
learns the flow's fate.

**A delivery nudge (`kick`) is lost to a crash.** The kick is only a hint: every pass — boot,
periodic recovery, the worker's timed wake — re-derives the ledger from the artifacts and
redelivers what is due, so delivery converges on the durable schedule, not on a request-path
signal. A repeated nudge is idempotent: the consumer's collection against an emptied directory
finds nothing (INV-CB-008).

**A plugin is removed with authorizations in flight.** Removal is abort-with-notice: casa counts
every unsettled hash — each attempt record, open or terminal, plus every live pending, claim,
result and consumer-held collect entry, less every hash a receipt token covers, an ack settling
the flow and not just its ledger entry — and on a non-zero count writes a strict-durable
`.removals` record before purging the directory. No purge proceeds on an unproven answer — a
record that will not go durable, or a listing or metadata read that faults, defers it rather than
reading as empty — at removal and at the orphan GC alike, which writes the same record before
purging a quiescent directory holding unacked attempts. The worker turns each
un-noted record into one operator note, notifying first and marking only a confirmed send, so a
crash there costs a duplicate rather than silence (INV-CB-007) — the same discipline the
budget-exhaustion note follows under INV-CB-008.

## Extension points

**Writing a consumer** means importing the protocol rather than re-implementing it:
`callback_spool` ships `mint`, `collect` and `ack` as the executable half of the contract.
Discover the spool through its `.index` entry, `mint(state, meta)` to start a flow, and on any
later life list `attempts/` (ignoring `.ack-*`). A `result_ready` record is collected by rename
and read *after* it; an ENOENT there is retryable and never ackable, since the attempt becomes
visible a moment before the result link lands. Persist the exchange in the consumer's own store
first, then ack — and **never unlink the held `.collect-*` file**, the flow's crash journal
until ack-teardown removes it with every other artifact of the hash. A `done` record is acted on
and acked the same way. Ack is the abort verb at any point after mint, whether casa has
recorded the flow or not. True means the link is closed and nothing of it remains at ack's
probes, durably. False means closure could not be confirmed: ack again later, and report an
erase as incomplete until an ack returns True.

**Relying on a nudge alone for durability** is the wrong model: the guarantee lives in the
attempt ledger every pass re-derives, not in the `kick`. A new result-delivery path
must leave an attempt file, or it can silently drop.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/callback_spool.py::CallbackSpool`
- `casa/rootfs/opt/casa/callback_spool.py::CallbackSpool.claim`
- `casa/rootfs/opt/casa/callback_spool.py::CallbackSpool.publish_result`
- `casa/rootfs/opt/casa/callback_spool.py::CallbackSpool.attempts_pass`
- `casa/rootfs/opt/casa/callback_spool.py::CallbackSpool.remove_plugin`
- `casa/rootfs/opt/casa/callback_spool.py::mint`
- `casa/rootfs/opt/casa/callback_spool.py::collect`
- `casa/rootfs/opt/casa/callback_spool.py::ack`
- `casa/rootfs/opt/casa/spool_fs.py`
- `casa/rootfs/opt/casa/callback_attempts.py::parse_envelope`
- `casa/rootfs/opt/casa/callback_attempts.py::terminalize`
- `casa/rootfs/opt/casa/callback_attempts.py::next_nudge_after_accept`
- `casa/rootfs/opt/casa/callback_episodes.py::kick`
- `casa/rootfs/opt/casa/callback_episodes.py::recovery`

**Tests**
- `tests/test_callback_spool.py`
- `tests/test_callback_attempts.py`
- `tests/test_callback_episodes.py`

**Related**
- [`architecture/callbacks.md`](../architecture/callbacks.md)
- [`architecture/plugins.md`](../architecture/plugins.md)
<!-- END SOURCEMAP -->
