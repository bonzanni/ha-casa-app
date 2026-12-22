---
last_reviewed: 2026-11-12
---

# Plugin data erasure at uninstall

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

How an uninstall can erase a plugin's data first: the `casa.eraseTool` and
`casa.eraseDataOnlyTool` manifest fields and the result convention a plugin author
implements, the one question Casa asks the operator, the finishing `plugin_remove` or
`specialist_uninstall` call that removes the plugin
only after a complete erasure, and the `plugin-env.conf` references Casa clears after an
Erase everything. The erase episode that runs the chosen eraser is
[`plugin-erase-episode.md`](plugin-erase-episode.md)'s. What a
removal discloses when nothing was erased is
[`plugin-removal.md`](plugin-removal.md)'s (INV-TOOL-007); the result broker
the capture lives in is [`plugin-result-contract.md`](plugin-result-contract.md)'s; the
grant identity of the Casa-dispatched turn is
[`plugin-setup-turn.md`](plugin-setup-turn.md)'s (INV-PLUG-027); the uninstall transaction
itself is [`specialist-bundle-transactions.md`](specialist-bundle-transactions.md)'s.

## Mental model

**Casa sequences the eraser; it never erases anything itself.** Only a plugin knows what
its data is and which consents it holds at its providers. So a plugin that wants its data
erased at uninstall declares a tool of its own that does it, and Casa's part is order and
authorization: ask the operator, run that tool while the plugin's MCP server still runs,
and remove the plugin only when the tool reported that the erasure is complete. Casa does
not delete the plugin's CLI-managed persistent data directory (`CLAUDE_PLUGIN_DATA`) on
any path, and it does not touch Home Assistant backups — a backup taken before the erasure
still holds the data, and every surface of this flow says so.

**The plugin-author contract is two things.** The manifest field, `casa.eraseTool`, names
the eraser: a lowercase ASCII tool name (`^[a-z][a-z0-9_]{0,63}$`), not the plugin's
`casa.setupTool`, and declared `"safe"` in the plugin's `casa.resultContract`. The last
condition is not decoration: the result broker refuses every non-setup tool of a plugin
that has not adopted the contract (INV-PLUG-017), so an eraser there could never run. The
tool takes no arguments, erases everything the plugin holds, revokes what it can at its
providers, and returns as its text result a JSON object:

```json
{"erasure": "complete", "report": "Deleted 3 feeds and withdrew the bank consent."}
```

`erasure` is `"complete"` or `"incomplete"`; `report` is prose for the operator, relayed
verbatim and cut at 4000 characters with a ` [truncated]` marker. Anything else — prose,
another value, a missing key, a non-string report, a tool error — is not a complete
erasure, and its raw text becomes the report. A plugin may also list its eraser in
`casa.protectedTools`; the question's card is then written knowing the plugin's own summary
for it, and its fallback text shows that summary, and the operator's Erase tap is the approval of exactly the one call (below). An optional
`unrecorded_vault_items`, a list of `{"title": str, "found": true|null}`, names vault items
the eraser left because nothing records the plugin creating them (`null`: the vault could
not be checked); it never changes the verdict.

**A plugin may declare two erasers.** `casa.eraseTool` erases everything, sign-ins
included. `casa.eraseDataOnlyTool` erases the data but keeps what a reinstall needs to
carry on without re-authenticating — for a bank feed, its bank sessions. The second field
has the same contract and must also differ from the first. A plugin may declare either, or
both; everything below about "the eraser" holds for each. A plugin that declares an eraser but no MCP
server to call it on is still treated as declaring one: the uninstall asks, and an Erase
choice can never complete (the episode is not dispatched), so it is never silently removed
as an ordinary plugin.

**One question, asked by Casa, and the tap is the authorization.** An uninstall that
includes a plugin whose resolved artifact declares a valid eraser — `plugin_remove` of a
plugin no specialist owns, or `specialist_uninstall` of a specialist whose owned plugins
include one — first posts a keyboard in the operator's DM, through the same challenge
coordinator the install-consent keyboards use: **Keep data / Erase data, keep sign-ins /
Erase everything / Cancel**, each erase option only when EVERY erasing plugin in the
uninstall declares that kind (`tools._offered_erase_choices`) — a plugin lacking it could
honour neither promise, and with no common kind only Keep and Cancel remain. The button
index maps to a choice id through the question's own list. The erasing buttons are red;
Keep and Cancel are not. The question is an approval card;
the model-written one is titled `🔐 Uninstall {what}: erase its data too?` and written from what each offered choice does and the erasers that choice runs, and the note that earlier Home
Assistant backups keep the data either way (`plugin_erase_consent.erase_card_request`); its
fallback, Casa's own question text (`plugin_erase_consent.render_erase_choice`), is titled by
its first line, `🗑 Uninstalling {what}`, and states all of them ([`approval-cards.md`](approval-cards.md)). It stays answerable for 600 s. The call that posted it
returns `erase_choice_pending` with nothing removed. An Erase tap records a single-use
choice bound to the operator, the uninstall subject (`plugin:<name>` or
`specialist:<slug>`) and the erasing artifacts as they were at question time, valid for
300 s, and records its kind; Keep and Cancel record nothing, because keeping the data is the ordinary removal.
Every tap continues the configurator with the exact call to make next, as one run Casa starts
for it, keyed by the question (`configurator_continue.start`,
[`configurator-approvals.md`](configurator-approvals.md)), and the DM message is edited to say
what happens; when that run cannot be started, the operator is told directly that nothing was
removed and to ask for the uninstall again. Nothing is reserved for it. The model can never
assert "erase" on the operator's behalf, nor pick the kind — `erase_data=true` runs the
kind the tap recorded, so a "keep sign-ins" tap can never become a clean slate or the
reverse: an `erase_data=true` call that neither finishes a
complete erasure nor consumes that recorded choice returns `erase_not_confirmed`, and one on
an uninstall that no longer includes an erasing plugin (an update dropped the eraser, say,
or another installed entry now shares its data)
returns `erase_unavailable`, as does one whose plugins no longer all declare the tapped
kind.

**Data another installed entry uses is not offered for erasure.** The CLI names a plugin's
data directory after its manifest name alone, so a specialist's own copy and another
installed entry of the same manifest name share one directory
([`plugin-removal.md`](plugin-removal.md), INV-TOOL-017). An eraser run for the copy being
removed would empty that directory, and revoke what it can at the providers, for the copy
that stays. So `tools._erase_specs_for` leaves such an entry out: for the erase step it is
a plugin without an eraser. Its removal asks nothing about it, keeps the data, and names in
`plugin_data_still_used_by` who still uses it. The entry that is removed last shares with
nobody and, if its own artifact declares an eraser, is asked about as usual.

**The step and the removal see one state.** The erase step runs under the plugin mutation
lock the removal commits under — `plugin_remove` holds it across both, and a specialist's
step runs inside its bundle transaction — on the registry as it stands under that lock. So
an update cannot land between the decision and the removal: an eraser it adds is asked
about, one it drops refuses `erase_data=true`, and an erased artifact it replaced is not
the one a complete record names. Posting the question or starting the episode happens
under that lock too; the eraser itself runs afterwards, outside it.

**Every tap, run and record belongs to one question.** Posting the question opens a new
question id for the uninstall subject (`plugin_erasure.QUESTIONS`) and replaces any open
one; a Keep or Cancel tap, and a Keep removal (`erase_data=false`), close it. The Erase choice is
bound to that id, the episode it starts carries it, and every erasure record the episode
writes is stamped with it; only the open question's choice starts an erasure and only its
records finish an uninstall. So asking again voids everything an earlier question
produced — an Erase tap on it, a run still in flight when it was replaced, a record it
left, or one left by an earlier installation of the same artifact (erased, removed with
Keep, reinstalled): only an erasure run for THIS question can finish it.

**Consuming the choice starts the erase episode.** The `erase_data=true` call that consumes
it removes nothing: it starts the episode that runs the chosen eraser in the background and returns
`erasure_running`. The episode is [`plugin-erase-episode.md`](plugin-erase-episode.md)'s.

**The finishing call removes.** A second `erase_data=true` call finds a complete record for
every erasing plugin at the artifact the registry resolves at that moment, consumes them,
and runs the ordinary removal, all under the mutation lock (above): an update that replaced
the erased artifact leaves no complete record for the installed one, so nothing is removed.
Its ok result carries `erasure: "complete"` and the reports
— `erase_report` for a `plugin_remove`, `erase_reports` (name and report per plugin) for a
specialist — and replaces the survival disclosure for the erased plugins with a
`plugin_data_note` saying that the plugin's own eraser reported its data erased and that
Home Assistant backups taken before still contain it. A specialist whose cascade also drops
owned plugins without an eraser keeps the ordinary disclosure for those, naming only them,
with the erased-plugins statement beside it as `erased_note`. `erasure_kind` says which
eraser ran, and the note says what that kind kept. When a complete erasure named
unrecorded vault items, the result lists them as `unrecorded_vault_items` (plugin, title,
found) and the note adds that they were left for deletion by hand.

**After Erase everything, Casa clears the plugin's references.** Casa never touches
1Password — deleting the vault items a plugin created is its eraser's job — but the
`plugin-env.conf` lines that point at them are Casa's. On the finishing call of an
everything erasure the names are computed under the mutation lock before the removal,
from the resolved snapshot: every name the erased plugins' `.mcp.json` references (either
`${VAR}` form) and their `casa.setupProvides`, minus every name another resolved plugin
uses (`tools._env_names_to_clear`). Once the removal committed, still under the lock, their
lines are deleted in one rewrite (`plugin_env_conf.remove_entries`), settled through a
cancellation of the caller before the lock is released; every conf writer
holds one lock across its read-modify-write, so a reference set meanwhile is neither lost
nor undone. The `plugin_env` reload that drops them from the environment runs after the
lock is released, entered the way `casa_reload` enters it, because its handler takes the
plugin guard itself. The result carries `env_references_cleared`. A data-only erasure, a
Keep removal and every refused call clear nothing.

## Contracts & invariants

**INV-PLUG-034**: A present `casa.eraseTool` or `casa.eraseDataOnlyTool` is accepted only as a lowercase ASCII tool name that is not the plugin's `casa.setupTool` and is declared `safe` in its `casa.resultContract`, and a `casa.eraseDataOnlyTool` only when it also differs from the `casa.eraseTool`; any other value — an explicit null included — refuses the install or update with `erase_tool_invalid`, and a stored artifact carrying one gets the artifact verdict `erase_tool_invalid`.

Enforced by `plugin_store.manifest_erase_tool` and `manifest_erase_data_only_tool`, called from manifest validation on the
install and update paths and from `artifact_verdict` on the stored-artifact path, the same
upgrade-path posture `casa.setupTool` has. What it does not cover: whether the declared tool
actually erases anything, which only the plugin can know.

**INV-PLUG-035**: An eraser's outcome counts as a complete erasure only when its result is a JSON object whose `erasure` is exactly `"complete"` and whose `report` is a string; every other result, a tool error, a turn that ended without the call, an elapsed wait and an undispatched turn are recorded as not complete.

Enforced by `plugin_erasure.parse_erase_result` and by the episode folding every other
outcome to a non-complete record. Reading anything looser as success would let a plugin's
prose ("done, all erased") remove the one tool that could still finish the job.

**INV-PLUG-036**: An uninstall that includes a plugin whose resolved artifact declares an eraser, and whose data directory no entry that stays installed uses (INV-PLUG-067), removes nothing until the operator answers Casa's DM question, which offers an erase option only when every erasing plugin declares that kind of eraser; only an erase tap on the currently open question authorizes an erasure, recorded as a single-use choice of the tapped kind bound to the operator, the uninstall subject, the erasing artifacts and that question and expiring after 300 s, and an erasure it starts runs that kind's eraser and no other; posting a new question replaces the open one and a Keep or Cancel tap or a Keep removal closes it, voiding every earlier choice; and an `erase_data=true` call that finds no complete erasure to finish and cannot consume the open question's choice starts nothing and removes nothing.

Enforced by `tools._erase_gate` in front of both removal tools and by
`plugin_erase_consent`, whose tap hook records the choice in the Telegram callback's commit
step. With no reachable operator DM the gate refuses (`consent_channel_unavailable`) rather
than removing. What it does not cover: a removal with `erase_data=false`, which is the
ordinary removal and asks nothing.

**INV-PLUG-037**: The erase step and the removal run under one hold of the mutation lock, on the registry as it stands there; an `erase_data=true` call removes only when a complete erasure record exists for every erasing plugin at the artifact the registry resolves under that lock, and it consumes those records there; a record counts only when it was written by an erasure run for the question that is still open; an incomplete record, a record for another artifact (including one an update replaced while the call waited for the lock), a record of an earlier or closed question (including one from a run that finished after a newer question was asked), a missing one, or an uninstall that includes no erasing plugin removes nothing.

Enforced in `tools._erase_gate`, which computes the erasing plugins from the registry at
the call and takes the records only when all are complete — a refused call spends none of
them. A complete erasure of one version therefore never removes another.

**INV-PLUG-040**: A `plugin-env.conf` line is deleted by an uninstall only after a removal that followed a complete Erase everything, and only for a name the erased plugins use and no other resolved plugin uses; a data-only erasure, a Keep removal and a refused or failed removal delete none; and every writer of the file holds one lock across its read-modify-write.

Enforced by `tools._env_names_to_clear` and `_clear_env_references`, both called under the
mutation lock the removal holds, and by `plugin_env_conf._WRITE_LOCK`. What it does not
cover: a name used only by a plugin that is not resolved at the call (a broken artifact),
which counts as unused; and the vault items themselves.

**INV-PLUG-041**: A finishing call whose complete erasures named unrecorded vault items lists each well-formed one (`found` exactly true or null, bounded) as `unrecorded_vault_items` with its plugin, and its note says they were left for deletion by hand, whichever eraser kind ran; a result that names none carries neither.

Enforced by `plugin_erasure.parse_unrecorded_vault_items`, carried on the erasure record,
and `tools._apply_erasure_to_disclosure`. What it does not cover: whether the items exist,
which only the plugin checked.

**INV-PLUG-067**: An entry being removed whose effective manifest name (`manifest_name`, else `name`) equals that of a registry entry that is not being removed has no eraser for the erase step: the question is not asked for it, a question asked for other plugins of the same uninstall does not name it, and an `erase_data=true` call starts no erasure for it; its removal is the ordinary one.

Enforced by `tools._erase_specs_for`, which both removal tools call under the mutation lock
on the registry as it stands there, through `tools._data_shared_with_installed` and the
sharing rule of INV-TOOL-017, which reads the registry's rows as written: a row the registry
rejects counts as an entry that stays, since an owned copy rejected for colliding with the
unowned one is accepted again once that one is removed. What it does not cover: an erasure
the operator authorized before the other entry was installed. The sharing is read when the
step runs, so an episode already started goes on to run its remaining erasers, and one
already complete has erased the data. Nor does it
cover a registry that cannot be read, where the eraser is offered as before; or two plugins
of one manifest name that are otherwise unrelated, which are treated as sharing because the
CLI gives them one directory.

## Failure behavior

**Nothing is removed on any arm but a complete one.** A pending question, a running
erasure, a refused `erase_data=true`, an incomplete, unreadable, errored, uncalled or
timed-out erasure, and a turn that could not be dispatched — no target role, no
operator Telegram chat, or a bus that refused the turn — all leave the plugin installed. The operator decides what
happens next; the configurator's recipe forbids removing the plugin without that answer,
since removal would destroy the one tool that can finish the erasure.

**The configurator cannot be started for the continuation.** A tap's continuation, or an
episode outcome, whose run cannot be started becomes an operator notice in Casa's own words,
never the plugin's report, and asks the operator to run the uninstall again, which asks
again.

**A removal fails after a complete erasure.** The finishing call consumed the records
before the removal ran, so a removal that then fails — a bundle transaction refused, say —
leaves the plugin installed with its data as the eraser left it. Running the uninstall again
asks the question again; Keep removes it.

**Clearing the references fails.** The removal stands; the result lists the names in
`env_references_not_cleared` and its note says Casa could not clear them, never that it
did, and the recipe removes them by hand.

**The reload after clearing fails.** The lines stay deleted and the removal stands; the
result carries `env_reload_ok: false`, and the recipe runs `casa_reload(scope="plugin_env")`.

**A restart mid-erasure.** The watch, the question ids, the choices, the records and the fence are all in process
memory. A restart loses them, which leaves the plugin installed — the safe side — and the
next uninstall asks again.

## Extension points

**A new removal path** that drops a plugin must pass the same gate before it removes
anything, and apply the erasure to its disclosure, or it removes an erasing plugin without
the question and reports its data as surviving when it was erased, or the reverse.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/plugin_erasure.py`
- `casa/rootfs/opt/casa/plugin_erase_consent.py`
- `casa/rootfs/opt/casa/plugin_store.py::manifest_erase_tool`
- `casa/rootfs/opt/casa/plugin_store.py::manifest_erase_data_only_tool`
- `casa/rootfs/opt/casa/plugin_grants.py::plugin_tool_names`
- `casa/rootfs/opt/casa/tools.py::_erase_gate`
- `casa/rootfs/opt/casa/tools.py::_erase_specs_for`
- `casa/rootfs/opt/casa/tools.py::_data_shared_with_installed`
- `casa/rootfs/opt/casa/tools.py::_deliver_erasure_outcome`
- `casa/rootfs/opt/casa/tools.py::_apply_erasure_to_disclosure`
- `casa/rootfs/opt/casa/tools.py::_offered_erase_choices`
- `casa/rootfs/opt/casa/tools.py::_env_names_to_clear`
- `casa/rootfs/opt/casa/tools.py::_clear_env_references`
- `casa/rootfs/opt/casa/tools.py::_reload_plugin_env_after_clear`
- `casa/rootfs/opt/casa/plugin_env_conf.py::remove_entries`

**Tests**
- `tests/test_plugin_erase_manifest.py`
- `tests/test_plugin_erase_identity.py`
- `tests/test_plugin_erasure_capture.py`
- `tests/test_plugin_erasure_episode.py`
- `tests/test_plugin_erase_flow.py`
- `tests/test_plugin_erase_kinds.py`
- `tests/test_plugin_erase_fence.py`
- `tests/test_plugin_data_still_used.py`

**Related**
- [`architecture/plugin-removal.md`](../architecture/plugin-removal.md)
- [`architecture/plugin-erase-episode.md`](../architecture/plugin-erase-episode.md)
- [`architecture/plugin-result-contract.md`](../architecture/plugin-result-contract.md)
- [`architecture/plugin-setup-turn.md`](../architecture/plugin-setup-turn.md)
- [`architecture/specialist-bundle-transactions.md`](../architecture/specialist-bundle-transactions.md)
- [`architecture/plugins.md`](../architecture/plugins.md)
<!-- END SOURCEMAP -->
