---
last_reviewed: 2026-12-18
---

# Specialist bundle transactions

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

What happens to an installed specialist after its install: the upgrade, rollback and
uninstall transactions, the owned-plugin generation each one publishes, the crash journal
that makes a bundle transaction recoverable, and the boot pass that finishes or quarantines
what a crash left. It does not cover install identity, consent and materialization
([`specialist-lifecycle.md`](specialist-lifecycle.md)), nor persona binding mechanics
(`architecture/personality.md`).
A handler's cancellation and the fence an outstanding journal puts on a slug's next
generation are [`specialist-bundle-journal-debt.md`](specialist-bundle-journal-debt.md).

## Mental model

**A sourced-plugin install is a journalled bundle transaction.** The pre-state of the
owned registry entries, the journalled tuple/sidecar files (the pending prior-rotation temporary included) and the slug's acknowledgements is
journalled before the visible swap; a sync-phase failure rolls that recorded state back,
and boot reconciliation replays or quarantines whatever a crash left. The journal's reach
is exactly what it records — component-store and plugin-store artifacts published earlier
stay put as inert residue, and the component-store publication is deliberately earlier
than the journal on both the install and the upgrade, so the journal can always resolve
what the incoming generation declares.

**One lock serializes every instance mutation.** Install, upgrade, rollback, uninstall and
the reconcile pass all run under the materialize lock, and mutations re-read the active
tuple inside it — a pre-lock read that went stale refuses as a concurrent mutation rather
than overwriting. The roles overlay a reload builds under that lock is consumed by the
agent loader *after* release (holding the non-reentrant lock across the load would
deadlock the resident reconcile), so a load that fails against a tuple swapped in that
window rebuilds the overlay once and retries before surfacing the error. Above it sits a
second, coarser lock that a whole *transaction* holds: each of the four lifecycle entry
points, and the specialist arm of a persona override, takes the lifecycle lock in the
worker thread around its entire body — the samples it takes, its journal, the registry
swap and both commits — so no other transaction can land between a transaction's tuple
commit and its sidecar publication. The library function holds it, never the tool
handler, because a handler's task can be cancelled while the thread it offloaded to runs
on; and it is taken after the plugin-tools lock and before the materialize lock, never
nested, never on the event loop.

**An uninstall may ask about erasure before any of this runs.** When an owned plugin
declares an eraser and shares its data with no entry that stays installed (INV-PLUG-067),
`specialist_uninstall` passes the erase step first, at the start of the
transaction body — under the mutation lock, on the owned entries as the registry holds them
there, before the journal is begun: it asks the operator Keep data / Cancel and the erase
options the plugins declare, runs the chosen erasers on an erase tap, and lets the
uninstall proceed only on a Keep
choice (`erase_data=false`) or once every erasing plugin reported a complete erasure for the
artifact installed now. An uninstall that answers `erase_choice_pending`, `erasure_running`,
`erase_not_confirmed` or `erase_unavailable` has begun no journal and swapped nothing, so
there is nothing to compensate; a transaction that fails after the step leaves the erased
plugins installed. The step is
[`plugin-erasure.md`](plugin-erasure.md)'s; a successful uninstall that followed it carries
the plugins' reports as `erase_reports`, and after an Erase everything the body clears the
erased plugins' `plugin-env.conf` references just after the journal completes, still inside
the transaction (INV-PLUG-040).

**The tuple pair and the sidecar pair rotate as one generation.** The commit that rotates
the active tuple into the retained prior rotates the active owned-plugins sidecar into the
prior sidecar in the same step, on the tuple's own no-op predicate — a byte-identical
sidecar is rotated all the same, and a tuple no-op rotates nothing — so the retained
sidecar is always the owned set of the generation the retained prior tuple holds. The
sidecar's desired-to-active publication that follows a bundle's registry swap moves no
prior at all. A promotion that fails leaves the outgoing pair pending as two temporaries
beside each other; the next commit of any tuple completes the pair, and a rollback
completes it before it reads either retained file, so what a rollback restores is the
immediately preceding generation and not the one before it. A rollback republishes the
owned set of the generation it restores; the arm that cannot swap the registry — a direct
library rollback — refuses a generation whose owned set differs rather than release a
tuple of one generation beside a registry of another. The retained binding is restored
under the model resolution in force at rollback time: when only the resolved model moved,
the binding is re-derived through the same three gates the loader uses before it is
compiled and committed. Every bundle's post-swap sequencer revokes, before its reload, the
event consents held on each removed artifact, approvals and denials alike, so a reinstall
or rollback to it asks again (#1671). In the same step it revokes the callback consents and
purges the callback spool of each owned plugin the swap dropped and of each one it added, by
name: a plugin that left a bundle and comes back is asked about again, and a plugin on both
sides of the swap keeps its consent (#1677; [`callbacks.md`](callbacks.md), INV-CB-003). The
compensating sequencer of a failed transaction resets none.

**An agent's own chat follows a committed change.** After a committed install, upgrade or
rollback, once the transaction has released its lock, the own-chat lifecycle's hook runs
(dormancy for a chat no longer declared, back for one declared again), and the bot's
self-setup runs again when the bound persona changed; the result says `own_chat: "offer_due"`
when the agent declares a chat it has no bot for yet, and, after an upgrade or rollback, no
offer of it still stands. Casa posts no offer itself: the
configurator says so in its answer and the resident makes the offer with `offer_own_chat`. A committed uninstall releases the agent's bot, and Casa posts the card that offers its
deletion; the result carries `own_chat: {bot, released}`. A hook's failure is logged and never
turns a committed change into a failed one: the next boot reconciles ([`own-voice-lifecycle.md`](own-voice-lifecycle.md)).

## Contracts & invariants

**INV-SPEC-022**: A specialist uninstall removes its owned plugins and its target and profile on operator plugins with unique names in one registry write. Compensation and boot replay restore the assignments. An upgrade keeps them even when the new version owns no plugins.

The uninstall journals each affected plugin's name, target position and optional profile.
If a name occurs more than once in the registry, uninstall leaves its operator assignments
untouched and out of the journal because replay could not tell the entries apart.
It uses the same edit as `plugin_unassign`, so other targets keep their order and profiles
and a plugin losing its last target stays registered with `targets: []`. The successful
result lists those plugins in `unassigned_from` only when there are any. Only uninstall
passes those names to the swap, so a rollback also preserves operator assignments.

**INV-SPEC-003**: An upgrade failure retains the complete prior active tuple; a rollback restores it.

Enforced by the upgrade core recording an error result without touching the running tuple,
and by the rollback core's restoration from the retained prior. Scoped by INV-SPEC-021
(`specialist-bundle-recovery.md`): a reclassifying upgrade that fails after its new version
is already active keeps that version, because the tuple it replaced cannot be restored whole.

On the receipt-bearing bundle arm the retention depends on something further back than
the core, because a *refusal* there runs the compensation, and the compensation rewrites
tuple files from the journal's recorded before-state. So the upgrade resolves everything
that before-state depends on **before it opens the journal**, the way the install does:
the receipt check, the operator's approval, the active-tuple read, the publication and
full verification of the incoming component, and the read of the pending candidate whose
already-supplied settings a retry merges, all happen first. Every refusal they can raise
therefore leaves no journal at all — nothing recorded, nothing to compensate. An
already-present component-store directory is verified rather than trusted, so a corrupt
one refuses here too.

The pending read is the one of those the bundle arm CONSUMES rather than merely repeats:
its result is handed to the upgrade core, so this arm reads that file once and does not
take the same fallible read back inside the window it was moved out of. An absent
candidate travels as an observation in its own right, distinct from "not looked at yet".
Every caller that reaches the core without a journal — the legacy no-receipt arm and every
direct library caller — still performs the read itself and raises the identical refusal;
the hoist is the bundle arm's ordering, not the core's authority.

What that ordering buys is bounded and worth stating exactly: it removes these refusals
from the compensation's reach. A failure raised later in the window still restores from
the recorded before-state, and that restore re-runs the capture sanitizer — which is lossless
only because of the door and the carry described next (INV-SPEC-020), and because a file the
incoming declaration strips is never written back at all (INV-SPEC-021).

What the capture is sanitized against is then carried rather than looked up. A captured
snapshot's keys are removed only because some component declares them secret, and the
declarations for every root a capture needs — the tuples' own, and the incoming one, read
off the component whose root digest was just checked — are resolved once at that point and
recorded in the journal itself. Every later consumer reads them from there: the runtime
compensation, and boot replay, which rebuilds its transaction from the payload alone. A
declaration is a list of key *names*, which is schema the component already ships; the
journal still holds no value and no secret-derived digest.

That leaves the case where a declaration genuinely cannot be obtained, and it is a
refusal rather than a record. "I cannot tell which of these keys are secret" is the right
answer to *may this go in a journal* and the wrong answer to *what was on disk before* —
and the compensation asks the second question. So the upgrade raises
`prior_schema_unreadable` with nothing staged, captured or compensated, and the operator's
tuple untouched and still in service. The install, the rollback and the specialist persona
override run the same door before their own journals and carry what it classified; the
uninstall does not, because removal stays unconditional (INV-SPEC-020). The refusal offers no uninstall and reinstall as its
recovery, and neither does this document: an uninstall deletes the instance directory, and with
it the saved settings the refusal preserved.

The retention is bounded to what the upgrade call leaves on disk when it returns. The
boot-time snapshot scrub reads the same declarations independently, with no journal and no
carried provenance, and is not covered by this invariant.

One explicit carve-out (#372): a retained prior that predates the secret-digest guard —
its digests tombstoned by sanitization, or its snapshot still carrying a
secret-classified key — is refused with a typed `legacy_prior` error instead of being
restored. The current active tuple is untouched and stays in service, and the slug has no
rollback *target* until its next upgrade rotates that active into the prior; the refusal says
so rather than recommending a reinstall, which an installed slug reaches only through the
uninstall that deletes the active tuple. The same applies to a prior sentineled by an upgrade
whose incoming schema reclassified a persisted plain key as secret.

One identity detail is easy to get wrong at exactly these commit points: a role's checksum
covers the model it *resolved to*, not just the model policy it declares. Every path here
that materializes a role while writing or checking a binding — commit, upgrade, rollback,
the reconcile pass — therefore has to resolve an operator-option model the way the agent
loader will, or it persists an identity the loader can only recover by re-deriving the
binding at the next load — which it does when the resolved model is the only thing that
moved, rewriting `active.yaml` in place without touching the retained prior or a staged
candidate (INV-PERS-016), and refuses otherwise. See `architecture/binding-rederivation.md`. The
rollback re-derives the retained prior the same way, behind the same gates (INV-SPEC-012).

**INV-SPEC-011**: A specialist's retained owned-plugins sidecar is the owned set of the generation its retained prior tuple holds: the commit that rotates the active tuple into the prior rotates the active sidecar into the prior sidecar in the same step, whatever the sidecar's bytes; a commit that rotates no tuple rotates no sidecar; a bundle rollback republishes the owned set of the generation it restores; every specialist-generation transaction — install, upgrade, rollback, uninstall, and a specialist persona override — runs whole under one lifecycle lock, so at every release of it the active tuple, the active sidecar and the registry's owned rows are one generation; a prior rotation whose promotion failed stays pending as a pair of temporaries, and a rollback completes that pair before it reads the retained generation, so the generation a rollback restores is the immediately preceding one; and a rollback that cannot swap the registry refuses a generation whose owned set differs.

Enforced in the tuple commit itself, which copies the active sidecar to its own temporary
beside the tuple copy and promotes both only when the tuple promotion completed; in the
completion step every commit and every rollback runs first; in the lifecycle lock each of
the five transactions takes around its whole body in the worker thread — a caller's role
is also checked there against the installed component's role under the live option
resolution, so an override compiled against a stale overlay refuses as a concurrent
mutation with nothing written; and in the direct rollback arm's typed `bundle_required`
refusal when the retained and active sidecars' plugin rows differ. A specialist persona
override made through the tool is journaled like the four bundle operations, so a raise
restores the captured state and boot reconciliation rolls an in-progress one back.

What it does not cover: a prior generation that predates the sidecar, which reads as the
empty set, as before. The other carve-out it used to name — a transaction cancelled
between its commit and its journal completion, whose in-progress journal boot
reconciliation restored over any generation committed after it — is no longer open:
INV-SPEC-013 ([`specialist-bundle-journal-debt.md`](specialist-bundle-journal-debt.md)) closes it for all four bundle handlers.

**INV-SPEC-012**: A rollback whose retained prior's role checksum differs from the prior component's role materialized under the current option resolution — with the component store's bytes still hashing to the prior's root and the persona identity and agent id unchanged — restores the prior with its binding re-derived for that role, committing the re-derived tuple; a prior whose store bytes drifted, or whose persona identity or agent id moved, is refused by name with the active tuple untouched.

Enforced in the rollback core: the prior's binding is compiled as stored while its role
checksum equals the retained component's role under the live options; otherwise it goes
through the loader's own re-derivation — the install root digest recomputed from the
component store must equal the prior root's suffix, the role must be that component's
under the current resolution, and the stored agent id must be the role's — and the
compile that follows compares the carried persona identity against the loaded pack. The
tuple committed is the re-derived one, so the operational-file marker carries the digest
that was persisted and the next load rewrites nothing. A gate refusal is the same typed
`compile_failed` a verbatim compile produced, its detail naming the root that drifted or
the field that moved.

What it does not cover: a prior that predates the secret-digest guard, refused as
`legacy_prior` as before; and the operational-file marker on a materialization that failed
after the commit, which the next reconcile pass rewrites.

## Failure behavior

Moved out of this document when it crossed the corpus size ceiling (#974). What a bundle
transaction does when it does not succeed — the pre-journal refusals, the sync-phase and
sequencer compensations, the boot replay/quarantine pass and the age sweeps that follow
it, and the race and failed-rotation refusals — is in
[`specialist-bundle-recovery.md`](specialist-bundle-recovery.md). The invariants those
behaviours satisfy are declared above, in this document, and in
[`specialist-bundle-journal-debt.md`](specialist-bundle-journal-debt.md).

## Extension points

**A new durable mutation in the bundle transaction** must record its before-state in the
journal and be restorable by rollback, or a crash leaves it outside recovery.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/specialist_install.py::upgrade_specialist`
- `casa/rootfs/opt/casa/specialist_install.py::rollback_specialist`
- `casa/rootfs/opt/casa/specialist_install.py::_rollback_core`
- `casa/rootfs/opt/casa/specialist_install.py::uninstall_specialist`
- `casa/rootfs/opt/casa/specialist_bundle_journal.py::reconcile_boot`
- `casa/rootfs/opt/casa/tools.py::_run_bundle_transaction`
- `casa/rootfs/opt/casa/specialist_install.py::_rederive_stale_binding`
- `casa/rootfs/opt/casa/personality_binding.py::InstanceDir.complete_pending_rotation`

**Tests**
- `tests/test_specialist_bundle_journal.py`
- `tests/test_specialist_rollback_owned_generation.py`
- `tests/test_specialist_rollback_model_flip.py`
- `tests/test_specialist_lifecycle_lock.py`
- `tests/test_specialist_rollback_persona_override.py`
- `tests/test_1095_open_conversation_regressions.py`

**Related**
- [`architecture/specialist-bundle-recovery.md`](../architecture/specialist-bundle-recovery.md)
- [`architecture/specialist-lifecycle.md`](../architecture/specialist-lifecycle.md)
- [`architecture/personality.md`](../architecture/personality.md)
- [`architecture/plugin-mutation-tools.md`](../architecture/plugin-mutation-tools.md)
- [`architecture/plugin-removal.md`](../architecture/plugin-removal.md)
- [`architecture/persona-lifecycle.md`](../architecture/persona-lifecycle.md)
- [`architecture/specialist-bundle-journal-debt.md`](../architecture/specialist-bundle-journal-debt.md)
<!-- END SOURCEMAP -->
