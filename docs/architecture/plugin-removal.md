---
last_reviewed: 2026-12-17
---

# Plugin removal

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

What a committed plugin removal discloses about what it leaves behind — whether it is
reported by `plugin_remove`, by the owned-set swap of a specialist bundle, or by a bundle
compensation. It covers the disclosure, not the removal: how a mutation orders its registry
commit against the convergence that follows, and what its envelope may claim about a
plugin's integration, are in [`plugin-mutation-tools.md`](plugin-mutation-tools.md); the
question a plugin that declares an eraser is asked first is in
[`plugin-erasure.md`](plugin-erasure.md); and the bundle transactions whose swap and
compensation the disclosure reports on are in
[`specialist-bundle-transactions.md`](specialist-bundle-transactions.md).

## Mental model

**A committed removal says what it left behind rather than claiming it was cleaned up.** It
discloses that the plugin's CLI-managed persistent data may remain and that no provider
revocation was performed, save for a plugin its own eraser reported completely erased, whose
report it relays instead (INV-TOOL-007). Why the data outlives the removal, and why the
answer is disclosure rather than deletion, are stated with that invariant below. Because the
Claude CLI keys that data directory on the plugin's manifest name alone, the disclosure also
names the installed entries that keep using the same directory (INV-TOOL-017), and no
erasure is offered for a plugin they share it with
([`plugin-erasure.md`](plugin-erasure.md), INV-PLUG-067). The
envelope that carries the disclosure is the mutation envelope of
[`plugin-mutation-tools.md`](plugin-mutation-tools.md), and INV-TOOL-005 there bounds its
wording.

## Contracts & invariants

**INV-TOOL-007**: A committed plugin removal reported by `plugin_remove`, by the owned-set swap of a SUCCESSFUL specialist bundle — install, upgrade, rollback or uninstall alike — or by a bundle compensation that measured the entry still removed — or that could not read the registry back and says so in the same envelope — discloses that the plugin's CLI-managed persistent data may remain and that no provider revocation was performed, save for a plugin its own eraser reported completely erased, whose report it relays instead (INV-PLUG-037); no removal-path string claims a deletion or a revocation Casa did not perform.

A plugin's persistent data directory belongs to the Claude CLI, not to Casa: it lives on the
config volume, the CLI injects its path, and it outlives every lifecycle operation Casa
performs. Nothing on the removal path touches it. So whatever a plugin stored there — an
OAuth token among the possibilities — is still there after `plugin_remove`, and installing
the same plugin again re-attaches to those bytes. Whether they still authorize anything is a
question about the provider, which Casa cannot answer in either direction. What was wrong
before #676 is that no surface said any of this: the removal result named only the retained
artifact.

The fix is disclosure, not deletion, and the choice was the operator's. Deleting would bind
Casa to an external path convention it does not own, where a derivation error is data loss
rather than a failed operation; and it would still revoke nothing at the provider, which is
where a grant lives. Disclosure is the part that is true under either option.

Enforced in the synchronous cores, after the registry commit: `_plugin_remove_sync` spreads
the disclosure into its ok payload — so a committed-but-not-ready outcome (INV-TOOL-004)
carries it too, since the survival fact is settled the moment the registry saves — and every
SUCCESSFUL specialist bundle adds it, naming the owned plugins its registry swap dropped. That
swap is where the four bundle operations become one door: an uninstall publishes an empty owned
set so every entry is dropped, an upgrade or a rollback publishes a new generation and drops
whatever it no longer carries, and an install drops any stale owned entry it replaces. So the
transaction records the dropped NAMES at the moment its swap is authoritative rather than
leaving the payload to re-derive them from the pre-swap set, which for an upgrade or a rollback
mostly names plugins that very operation re-published. A successful swap needs no read-back to
confirm it: it is atomic, it saved, its sequencer then succeeded and its journal completed, all
inside the plugin-tools mutation lock. A reclassifying upgrade kept after its new version is
already active (`kept_new_version`, INV-SPEC-021) rolls nothing back, so it discloses what its
swap dropped exactly as a success does. The one other `ok:false` envelope whose registry mutation can persist, the
`compensation_failed` arm of a failed bundle sequencer, discloses on measurement rather
than on the flag: a failed compensation does not establish that the removal survived, because
the rollback restores the registry in its first step and then does fallible work, so the arm
reads the registry back and names only the entries actually still absent. That arm also states what now holds — the undo record is
still standing, further changes to that specialist are refused, and a restart is what lets boot
reconciliation finish or quarantine it (INV-SPEC-014) — because it was the one arm of the three
with no such sentence, telling least at the moment an operator can still act. It measures the SAME
set the success payloads disclose — what the swap dropped, not what the transaction captured —
because a read-back can only narrow a candidate set, and the arm that cannot read gets no
narrowing at all: fed the captured set, it would name plugins the operation had just
re-published. That measurement decides
WHICH names are disclosed, and the operation is not part of that decision — any of the four can
reach this arm with an entry still gone. What the measurement cannot decide is whether there was
anything to measure: a pending-configuration or error upgrade never swaps the owned set and
hands the UNCHANGED set through in the same field, so the transaction records whether it
actually swapped, and one that did not says nothing — including on the indeterminate arm,
where there is nothing to read back that could correct it. A read that fails
establishes nothing either way and the envelope says so, while still stating the two facts
that hold regardless — the plugin's CLI-managed persistent data was not deleted, and no
provider revocation was performed. The shipped surfaces say the same thing: the tool's own description, the plugin
removal recipe, and all four specialist recipes — install, upgrade, rollback and uninstall —
each instructing the configurator to relay the note rather than restate it as a deletion, and the
three that can now receive it from a successful swap naming that arm too, since there the
removal is confirmed rather than measured or unknown. A payload no recipe relays is a
disclosure the operator never sees, so the payload gate and the recipe gate cover the same
set of doors. The plugin removal and specialist uninstall recipes make two exceptions to
relaying the note as it is: for a plugin named in `plugin_data_still_used_by` (INV-TOOL-017)
the configurator says only that its saved data stays because the plugins listed for it still
use it, and suggests no revocation at the provider; for a plugin it knows connects to no
outside account or service — no sign-in, no setup, no secrets — it may leave the
authorization and provider part out. When unsure, it relays the note as it is.

**A plugin that declares an eraser is asked about first**: the question and the finishing
`erase_data=true` call are [`plugin-erasure.md`](plugin-erasure.md)'s, the erase episode is
[`plugin-erase-episode.md`](plugin-erase-episode.md)'s.

The wording is bounded by INV-TOOL-005, which is why it reads the way it does. `may remain`,
because Casa cannot see whether the plugin ever stored anything; and
`provider_revocation_performed: false` names an operation Casa did not perform rather than the
grant's state, which Casa has no standing to report in either direction.

What it does not cover: envelopes that describe no persisting removal carry none of it — the
pre-commit refusals, `plugin_unassign`, `plugin_update`, and the rolled-back arms, where the
entries are back, and a bundle that never ran its swap, which the paragraph above separates from
one that did. Saying what the statement covers in the statement rather than only in this paragraph is the point —
an invariant whose exclusions live below it is still false as declared, and it is the
declaration that gets read. What it genuinely does not reach is a removal path that RAISES after the registry commit — any
bundle whose sequencer raises, where compensation runs and the exception propagates, and equally a
direct `plugin_remove` whose reload-and-verify tail raises. In both the mutation has
committed and there is no result envelope to carry the disclosure, so the operator gets a
hard error where a persisting removal went unstated. That is a bounded, non-silent gap: the
error is loud, and every recipe on a removal-capable path — the plugin removal one and all
four specialist ones — tells the configurator to say the removal may have taken
effect, that the plugin's CLI-managed persistent data was not deleted and no provider
revocation was performed either way, and to check with `plugin_list()`. That fallback is the
same shape in all five, because the gap is: an invariant about envelopes says nothing where
there is no envelope. Closing it properly means converting exception
handling on these paths into structured outcomes — a different change, and one that touches
every bundle tool rather than the removal ones.

**INV-TOOL-017**: A committed removal that discloses a removed plugin's persisting data (INV-TOOL-007) — reported by `plugin_remove`, by a successful owned-set swap, by a library-kept upgrade, or by a failed compensation that measured the entry still removed — also names, in `plugin_data_still_used_by` and in one sentence per such plugin appended to `plugin_data_note`, every entry left in the registry it read whose effective manifest name (`manifest_name`, else `name`) equals the removed plugin's; with no such entry, or with a registry it cannot read, the disclosure carries neither, and a removal that succeeded after the plugin's own eraser reported it completely erased no longer names that plugin.

The CLI derives a plugin's data directory from its manifest name alone (the rule
`plugin_data_dir` follows, in [`plugin-continuations.md`](plugin-continuations.md)), so a
specialist's owned copy `<slug>.<name>` and any other installed entry whose manifest name is
`<name>` share one directory. Removing one of them leaves that directory in use by the
others. `plugin_data_still_used_by` maps each such removed name to the sorted names of the
entries still using its directory, and the added sentence says that the directory stays in
use and that revoking at the provider would end that access too; it says nothing about
whether anything is stored there. The effective manifest name is derived as `plugin_registry`
derives it for its collision pass, but compared across every target, since the directory
does not depend on one; the comparison reads the registry as the removal left it:
`_plugin_remove_sync` reads the registry it has just saved, the swap disclosure
(`_swap_removal_disclosure`) and the failed-compensation arm read the transaction's
registry, and the library-kept upgrade arm, which gets no transaction back, reads the
registry at its standing path. When a removal succeeded after a complete erasure, the erased plugin's
entry and sentence go with the rest of its survival disclosure
(`_apply_erasure_to_disclosure`); a removal that did not end `ok` keeps them.

## Failure behavior

**A removal path raises after the commit.** There is then no result envelope to carry the
disclosure, and the operator gets a hard error where a persisting removal went unstated.
The gap is bounded and loud rather than silent, and every recipe on a removal-capable path
tells the configurator to say the removal may have taken effect, that the plugin's CLI-managed
persistent data was not deleted and no provider revocation was performed either way, and to
check with `plugin_list()`.

**A removal's caller is cancelled after the commit.** The registry write runs in a thread
and a thread cannot be cancelled, so a cancellation cannot stop a removal from committing —
it can only stop the tool from continuing. Everything a committed removal owes DURABLY —
retiring its setup obligation, invalidating its lifecycle grants and trigger consents,
revoking its persisted callback consents and purging its callback spool, and revoking the
event-subscription consents it held as a subscriber (#1657) — therefore runs as
one unit that is drained to completion through repeated cancellation before the tool
propagates it. Only the runtime reload is abandoned, because it is the one step that can be
held indefinitely and no durable consequence may wait on it. That ordering is why the
callback teardown runs before the reload rather than after it: the plugin is already absent
from the registry when the commit returns, and the callback reconcile computes from
registry resolution, so for an absent plugin an earlier revocation can produce no route and
no pending consent. Of the routes, the settlement itself drops only the removed plugin's
event subscriptions, with their consents; the rest of the runtime overlay stands until the
reload. A cancelled removal, like a raising one, returns no envelope.

**A plugin leaves through a specialist bundle's owned-set swap.** It is not `plugin_remove`
that runs, so the bundle's sequencer does the callback part of that teardown itself: before
its reload it revokes the persisted callback consents and purges the callback spool of every
owned plugin the swap dropped, as it revokes the event consents held on a removed artifact
(#1677, #1671; [`specialist-bundle-transactions.md`](specialist-bundle-transactions.md)).
Neither waits for a reconcile's prune, which any resolver issue in the registry skips.

**The registry cannot be read for the sharing check.** A swap disclosure, a library-kept
upgrade or a failed compensation whose registry read fails, or reads invalid, adds neither
`plugin_data_still_used_by` nor the sentence: the disclosure is then exactly what
INV-TOOL-007 states. The compensation arm that could not read the registry back at all
discloses on its indeterminate note and never carries the field.

## Extension points

**Closing the gap a raising removal leaves** is the one extension INV-TOOL-007 names: where a
removal path raises after the registry commit there is no envelope to carry the disclosure,
and closing that "means converting exception handling on these paths into structured
outcomes — a different change, and one that touches every bundle tool rather than the
removal ones."

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/tools.py::_plugin_data_disclosure`
- `casa/rootfs/opt/casa/tools.py::_swap_dropped_names`
- `casa/rootfs/opt/casa/tools.py::_swap_removal_disclosure`
- `casa/rootfs/opt/casa/tools.py::_absent_owned_names`
- `casa/rootfs/opt/casa/tools.py::_plugin_data_still_used_by`
- `casa/rootfs/opt/casa/tools.py::_owned_still_used_by`
- `casa/rootfs/opt/casa/specialist_install.py::_removed_owned_names`

**Tests**
- `tests/test_plugin_tools.py`
- `tests/test_tools_specialist_install.py`
- `tests/test_plugin_data_still_used.py`

**Related**
- [`architecture/plugin-mutation-tools.md`](../architecture/plugin-mutation-tools.md)
- [`architecture/plugin-erasure.md`](../architecture/plugin-erasure.md)
- [`architecture/specialist-bundle-transactions.md`](../architecture/specialist-bundle-transactions.md)
- [`architecture/plugin-continuations.md`](../architecture/plugin-continuations.md)
<!-- END SOURCEMAP -->
