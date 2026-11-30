---
last_reviewed: 2026-11-24
---

# Persistent state

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

What this application writes to disk, how it treats a file that is missing or corrupt, and
what that means for recovery. It deliberately does not enumerate every file — that list
changes faster than a document can track, and the modules that own each artifact are the
authority. What is stable, and what this document is for, is the *pattern*.

## Mental model

**Two roots with different meanings.** One is mapped and operator-visible, holding
configuration and installed content. The other is application-private runtime state:
registries, ledgers, secrets, working folders, queues and reports.

**Operator-visible does not mean version-controlled.** Only a whitelist of the mapped root is
tracked — agents, policies, bindings, schema, and the plugin registry. Personas,
receipts, specialist instance tuples, installed stores, staging areas, agent homes and the
environment file are all present, all operator-visible, and none of them admitted by it. If you are relying on git history to
recover something there, check the whitelist first.

**Not everything a turn keeps is state.** A delegated run's [scratchpad](scratchpad.md) is memory
alone: no file, no inventory entry, no corrupt-file policy, and every such pad is gone after a
restart. A background job's pad is the exception, below.

**A missing file is usually a valid empty state, not an error.** Most loaders treat absence
as "nothing yet" and carry on. That is why a fresh install and a wiped state directory both
boot cleanly.

**Corrupt-file policy is not uniform, and that inconsistency is the thing to know.** Across
the state files there are at least four different behaviours: rename the bad file aside and
start empty; back it up under a different suffix and start empty; **overwrite it in place
with an empty value, preserving no copy**; and **raise, with no recovery at all**. Two of
those lose data, and one of them stops the load. Before assuming a corrupt file is
recoverable, read that specific loader — the neighbouring one probably does something else.

**Atomicity is a property of individual writers, not of the system.** There are helpers that
write to a temporary file, flush and fsync it, replace, then fsync the containing directory —
the last step makes the *rename itself* durable across a power crash, so a later write cannot
survive while an earlier one's directory entry vanished. The directory fsync is best-effort
(content durability and the caller's success signal never depend on it). Writers that use the
helpers are atomic; writers that do not are not, and several ordinary paths do a direct
write. Some repair paths — including one that rewrites a corrupt file — are themselves
non-atomic.

**Some state is produced by things this application does not control.** Plugin outbox
directories and a plugin job's working folder receive content from child processes and
plugins. There is no
closed inventory of what appears there.

**A stored Telegram message names its bot.** Every record that keeps a Telegram message —
a job's posts, a scheduled question, a stored confirmation's card, the job journal's notice —
stores its address as `[bot_id, chat_id, message_id]`, and every stored Telegram origin or
delegation row keeps its route (`_tg_bot`). Those loaders are strict: an entry without its bot
is refused and logged, and the rest of the file loads. State written without the bot is not
converted. `/data/telegram-casa-bot.json` (0600) holds the id Casa's bot last verified and a
digest of its token, so a restart knows that id before the bot reconnects; a malformed file is
ignored ([`telegram-bots.md`](telegram-bots.md)).

**One tree holds content the operator sent, and it is kept by promise, not by space.**
`/data/agent-inbox/<role>/` holds the files the operator sent in Telegram, each under a
Casa-generated name beside a small display-name record. An hourly sweep deletes a file seven
days after publication — the retention its acknowledgement promised — and removes anything in
the readable directory that Casa did not write; it never deletes for space, so a full folder
refuses the next upload instead. Boot removes any half-published upload a crash left behind.
Its contract is [`inbound-files.md`](inbound-files.md).

**Files passed between plugins are kept by age, too.** `/data/handoff/<producer>/<id>/` holds
one file each, published by a plugin or by Casa for another plugin to take; `CASA_HANDOFF_DIR`
relocates the tree. An hourly sweep deletes a file seven days after the time in its `<id>`,
removes anything that does not follow the layout, and reclaims a publication a crash left
half-done after an hour; it never deletes for space, so a full folder refuses the next
publication instead. Its contract is [`plugin-handoff.md`](plugin-handoff.md).

**A background job's unread operator messages have a file each.** `/data/job-inbox/<id>.json`
(0700 directory, in the private-state inventory) holds the operator messages handed to one job
until its session has read them, or until they were told as lost; the file goes with the job,
and boot settles one a crash left behind. Its contract is
[`background-job-message-journal.md`](background-job-message-journal.md).

**A background job's scratchpad has a file too.** `/data/job-pads/<id>.pad` (0600, in a 0700
directory in the private-state inventory) holds the job's notes as one JSON list of lines,
rewritten atomically on every change; a resume loads it. An unreadable or invalid file is logged,
left in place and read as an empty pad, which the next change overwrites. The file goes when the
job ends, and boot removes one whose job is unknown or durably ended. Its contract is
[`scratchpad.md`](scratchpad.md) (INV-PAD-010).

**Memory has a directory of its own, and a registry of everywhere else it lives.**
`/data/memory/` (0700, in the private-state inventory) holds `memory.db`, a SQLite store in
WAL mode reached only through one connection owner, one transaction per connection. Boot
checks and migrates it; a failure leaves the file untouched and memory unavailable, never
an empty store reported as healthy. Memory that lives outside the directory — SDK
transcripts, `sessions.json`, explanation records — is listed with the directory's own contents in one registry, together with the staging-file
names their atomic writers leave on a crash. For that reason `sessions.json`'s writer names
its staging file after its target, while the shared writer's default name stays generic.
Its contract is [`memory-store.md`](memory-store.md) (INV-MEM-025). A memory wipe is
recorded as `/data/memory/maintenance.json` and carried out at the next container start,
before any service, over exactly that registry; while the file exists `setup-configs.sh`
leaves a real `/root/.claude/projects` where it is
([`memory-wipe.md`](memory-wipe.md), INV-MEM-035).

**Two stored fields carry a disclosure a payload owes.** A reminder entry in a role's
`triggers.yaml` may carry `output_note`, and a durable job row carries `output_note` — the
resolved Casa line the payload's authoring turn owed, stored beside the payload rather than
inside it, so the turn that finally sends it prepends the line whatever its model writes.
The trigger schema declares the key; the job codec writes it on every row and decodes a row
without it as owing nothing. Their contract is [`output-boundary.md`](output-boundary.md)
(INV-OUT-003).

**Agents' own bots** keep their state under `/data`: `agent-voices.json` (one record per agent
and per bot, set aside when corrupt or foreign, owner-only; an agent's record also keeps
every handle it was ever offered, a pending change to a new bot, and the handle it moved
from until its new chat opens), the held journals
`agent-voices/held/<bot>.jsonl`, and, when no vault name is in effect, each agent's token in
`agent-voices/tokens/<role>` ([`own-voice-lifecycle.md`](own-voice-lifecycle.md)). The
groups the operator allowed a specialist's bot to answer everyone in are
`agent-voices-guests.json` (per role and chat, each entry bound to the component installed
when it was made; saved whole, atomically and owner-only; a file not of its shape is moved
aside to `.corrupt` and the store starts empty — [`guest-summons.md`](guest-summons.md)).

**Which vault item holds each of Casa's own logins** is `/data/logins.json` (0600, in the
private-state inventory): per login, the `op` id of the item the resident assistant chose,
or `null` where the choice is unknown, saved whole and atomically. A missing file means
nothing was chosen. A file that is not of its shape is logged as an error, its content copied
to `logins.json.corrupt` (0600, under the inventory's `/data/*.corrupt` entry), and it is
replaced by one that records every choice as unknown: no login then reads any vault item, the
default one included, until it is connected again ([`logins.md`](logins.md)).

**Secrets without 1Password have a directory of their own.** `/data/vault/` (0700, in the
private-state inventory) holds `casa.kdbx`, the built-in secrets store's KeePass database,
and `key`, the text that opens it (both 0600; no key file when `CASA_VAULT_KEY` supplies the
key). One service owns them. The database is replaced atomically on every save; when it
exists and cannot be opened — no key, a wrong key, a damaged file — nothing in the
directory is created, replaced or removed (INV-VAULT-004,
[`builtin-secrets-store.md`](builtin-secrets-store.md)).

**The address book has a directory of its own.** `/data/contacts/` (0700, in the
private-state inventory) holds `contacts.db`, a SQLite store in WAL mode with one
transaction per connection: a read-only copy of each address-book source and the marks Casa
keeps about people. Boot creates or migrates it; a failure leaves an existing file as it was
and contacts unavailable, and Casa boots either way. A failed sync leaves the people,
numbers and marks as they were ([`contacts.md`](contacts.md), INV-CONTACTS-002).

**The phone line has a directory of its own.** `/data/phone/` (0700, in the private-state
inventory) holds `phone.db`, a SQLite store in WAL mode with one transaction per
connection: the phone line's stored settings, voices and grants, a row per call (its
outcome, action log, record and whether its first line reached the operator), and each call's transcript until it expires 30 days after
the call, when a nightly job deletes it; audio is never kept. Boot opens it only with
`phone_enabled` on. A failure leaves an existing file as it was and the line answering calls
unrecorded ([`phone.md`](phone.md)), and Casa boots either way.

## Contracts & invariants

**INV-STATE-001**: Only an explicit whitelist of the mapped configuration root is admitted into version control.

Enforced by the ignore file written and reconciled at boot. Being under that root implies
visibility, not history.

What it does not cover: ignore rules gate *admission*, not eviction. A path that is already
tracked — from before a whitelist change, or force-added — stays tracked and keeps recording
history until something removes it from the index; nothing here does.

**INV-STATE-002**: A missing state file is a valid empty state for most loaders; a corrupt one is handled per-loader and inconsistently.

Stated as an invariant because the *inconsistency* is what a reader must carry. There is no
single policy to rely on.

**INV-STATE-003**: Atomic replacement is applied by specific writers that opt into it, not by a storage layer.

What it does not cover: direct writes elsewhere, and repair paths that rewrite a damaged file
without the same protection.

**INV-STATE-004**: Where a registry commits to disk before publishing in memory, the on-disk state leads.

This is the pattern that keeps a process from believing something that was never persisted.
The job registry is the genuine example: it builds a detached candidate snapshot, writes it,
and only then assigns it to live memory. The engagement registry's *strict* terminal
transition achieves a related guarantee by the opposite means — it mutates the shared record
provisionally, writes, and rolls the mutation back on failure — so a lock-free reader can
observe the provisional state during the write there; what is guaranteed is restoration, not
disk-first visibility.

What it does not cover: the pattern is opt-in per write path, and the engagement registry's
legacy direct status mutators write their tombstone non-strictly — a failed write there is
swallowed with a warning, leaving memory terminal while disk is not. Where disk-leads
matters, check which of the three shapes the path you are on actually has.

**INV-STATE-005**: Private runtime state has one declared inventory of paths and modes, and is repaired to it once on every boot, from `casa_core.main()` before any channel starts.

The inventory is the only thing that decides which paths are private; it names each path, its
mode, and what is exposed if the entry regresses. Individual files are tightened under the
private root, which itself stays traversable; directories are tightened at the top only,
because without execute permission for others nothing beneath is reachable by name, so the
pass never recurses. Repair runs once on every boot, from `_repair_private_state()` in the
application's start-up, before any channel or agent starts. Repair, not the write sites, is
what fixes an already-deployed install — its files already exist world-readable, and an atomic
write with no explicit mode preserves an existing file's mode, so a store whose next write is
days away would otherwise stay exposed.

What it does not cover: the two roots themselves (`/data` and `/config`) stay traversable —
this is a per-path mode boundary, not a filesystem namespace boundary. Repair failures are
logged and stop nothing: a bearer-credential path that cannot be made root-only is logged at
CRITICAL and refuses nothing. An already-open file descriptor is
unaffected by a mode change, and one report file is deliberately left world-readable because
a shipped configurator recipe reads it. The default mode of the shared atomic writer stays
world-readable on purpose, so private call sites opt in explicitly.

## Failure behavior

**A state file is absent.** Almost always treated as empty, and often created on first write.

**Session pointers are actively reaped, and webhook sessions never survive a boot.** A
six-hour sweep removes expired entries, and entries with malformed or missing activity
timestamps that name no transcript, hard-deleting their SDK transcripts best-effort — a
stored pointer is not indefinitely durable. An entry naming a transcript is never removed
before the session's freshness window plus the transcript retention
(`TRANSCRIPT_RETENTION_DAYS`, default 30) has passed, and its transcript is deleted only
where no unconfirmed run names it (INV-MEM-031, `architecture/memory-lifecycle.md`); the
run registrations themselves live in `memory.db`'s `transcript_runs` table (ids and times,
no content). A reset removes an entry without losing the conversation, whose words were
captured as they were said (`architecture/memory-lifecycle.md`). The TTLs are environment-tunable: `SESSION_TTL_DAYS` (default 30)
and the much shorter `WEBHOOK_SESSION_TTL_DAYS` (default 1). And a boot-time purge drops *every* webhook-scoped session
unconditionally, so webhook conversation continuity deliberately does not survive a
restart even though the registry file does.

**Engagement transcripts are reaped by the engagement's record, not by a pointer.** Once an
`in_casa` engagement's terminal status is on disk and the retention has passed, a separate
pass deletes the CLI sessions that record names (INV-ENG-027,
`architecture/engagement-transcript-reaping.md`), and a delegated session goes by its run's
row (INV-ENG-028, `architecture/engagement-transcript-reaping.md`); sessions nothing names are not touched.

An entry also records the digest of the structural prompt surface the session was
created with — the delegates and background jobs the agent could reach at
that moment, and for the butler the names of the Home Assistant tools the facade had
published, the read clearance the session was created for when it is not `private`, and a
role's main's rules and list of colleagues. It
is what lets the next turn tell that a resumed conversation's pinned
system prompt no longer describes the agent's capabilities and start a fresh session
instead (INV-TURN-012, `architecture/turn-loop.md`). An entry written before that field
existed carries none, and is treated as a mismatch rather than as agreement: a prompt
that was never observed cannot be certified as current.

An entry also records whether the session is scheduled — whether a turn Casa's own
schedule fired (a trigger or reminder prompt, a scheduled question's continuation, a
delegated result returning into such a conversation) registered it. Every registration
writes it explicitly, from the reserved marker Casa's scheduled dispatch stamps and never
from the message type or the speaker; once true it stays true for that entry, because a
key is either a schedule's label or a person's chat. It has three read states: true, false,
and absent — an entry written before the upgrade that added it has none, and absent is read
as *unknown*, never as "not scheduled".

A session entry may also carry two advisory resume-fault fields — the fault-streak state
of the turn loop's INV-TURN-008 (`architecture/turn-faults.md`), persisted with the entry
and restored on write failure so disk and memory never disagree about the streak. Absent
or malformed fields read as no streak, and fields naming a sid the entry no longer holds
are inert.

**A state file is corrupt.** Depends entirely on which file. Some are preserved under a
different name before being replaced; at least one is overwritten with no copy retained; at
least one raises rather than recovering. Check the loader.

**A write fails in an atomic writer.** It raises to its caller rather than leaving a partial
file. The temporary file is what absorbs the failure.

**A write fails in a direct writer.** There is no general guarantee. A partially written file
is possible, and it becomes the next run's corrupt-file case.

## Extension points

**A new state file** needs five decisions made explicitly, because none is inherited: where
it is created, what a missing file means, what a corrupt one means, whether the write is
atomic, and — if it is under the mapped root — whether it should be tracked. Adding a file
there does not make it version-controlled.

**Anything that must not be lost** should use the atomic helpers and should decide its
corrupt-file policy deliberately. Preserving the damaged copy costs a rename and is the
difference between a diagnosable failure and a silent one.

**What survives an uninstall** is decided by the host from the volume mapping, not by
application code. This repository does not determine it, so do not infer retention from what
the code writes.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/atomic_io.py::atomic_write_json`
- `casa/rootfs/opt/casa/atomic_io.py::atomic_write_text`
- `casa/rootfs/opt/casa/session_registry.py::SessionRegistry`
- `casa/rootfs/opt/casa/explanation_store.py`
- `casa/rootfs/opt/casa/config_git.py::init_repo`
- `casa/rootfs/opt/casa/private_state.py::enforce`
- `casa/rootfs/opt/casa/casa_core.py::_repair_private_state`

**Tests**
- `tests/test_atomic_io.py`
- `tests/test_session_registry.py`
- `tests/test_explanation_store_concurrency.py`
- `tests/test_private_state.py`
- `tests/test_private_state_refusal.py`
- `tests/test_private_state_write_sites.py`
- `tests/test_private_state_dropped_uid.py`

**Related**
- [`architecture/configuration.md`](../architecture/configuration.md)
- [`architecture/engagements.md`](../architecture/engagements.md)
- [`architecture/memory.md`](../architecture/memory.md)
- [`architecture/memory-store.md`](../architecture/memory-store.md)
<!-- END SOURCEMAP -->
