# Recipe: roll back an installed specialist

Use after a bad upgrade — or to undo a specialist's first persona override, which rotated its
component-default binding into the same retained prior. No re-fetch, no consent prompt — the
retained prior tuple's bytes are already pinned (in CAS, or under the installed personas root)
from when it was active.

1. Confirm WHICH specialist and that the operator wants the immediately-prior tuple specifically —
   a version, or the pre-override binding (rollback is one generation back, not "pick a
   version"). Confirm the owned-plugin consequence in step 2 with them too, BEFORE the call.
2. `specialist_rollback(slug=...)`.
   The call republishes the retained prior's owned plugin set too, in
   the SAME call: a plugin the CURRENT version owns but the prior generation did not is removed,
   and anything the prior generation owned is restored — atomically with the tuple itself, no
   separate plugin step. The retained owned-plugin generation is always the one the retained
   prior tuple belongs to (the two rotate together), so undoing a persona override republishes
   the SAME set the specialist owns today and drops nothing — the removal relay below fires only
   when a VERSION rollback drops a plugin the prior version never had; `plugin_list()`
   afterwards shows what is left. A rollback after a model change (the `primary_agent_model`
   option, or an image release moving an alias) restores the prior with its binding re-derived
   for the model now in force; it is refused only when the retained component's bytes drifted
   or its persona identity moved. If it returns `kind: "no_prior_tuple"`, nothing was ever
   retained (the specialist was never upgraded or overridden). If the result carries
   `plugin_data_note` — on ANY outcome, including an `ok:false` result that
   carries no `state` at all — relay it verbatim with the names in
   `plugin_data_plugins`, exactly as `recipes/plugin/remove.md` step 4
   describes. Do not restate it as a confirmed removal unless the note itself
   says so: the note says which of the three it is — the successful owned-set
   swap dropped those entries, or a failed compensation left them measured
   still removed, or Casa could not read the registry back and does not know. If the call RAISES instead of returning a result,
   its owned-set swap may already have committed with no envelope to carry
   that note. Say so: an owned plugin may have been removed, and if it was,
   the same survival applies — no plugin data was deleted and nothing was
   revoked at the provider. Run `plugin_list()` to see which entries are
   gone.
3. On any `ok: false`, stop: edit nothing and commit nothing; relay the result's `outcome` as
   written (when it has none, its `kind` and any `detail` it carries), and say nothing about which version runs or is
   in place beyond what `outcome` says. When it has `compensation_failed: true`, also tell the
   operator that Casa must be restarted before this specialist is changed again.
   On `ok: true`: `config_git_commit` (it records the rollback; the restored version was already
   loaded when `specialist_rollback` returned), then your answer — see `completion.md`.

## Common mistakes

- Calling `specialist_rollback` more than once expecting it to keep stepping further back — it
  exchanges the active tuple with the SINGLE retained `active.prior.yaml` (and the owned plugin
  set with it); it is not a version history. A second call after a successful rollback
  swaps them back again, re-applying what the first call undid; `kind: "no_prior_tuple"` is
  returned only when nothing was ever retained.
- Skipping the commit — the restored version is already loaded, but the change is not
  recorded. Messages delivered to the specialist after the rollback run with the restored
  plugin set; a turn in flight keeps its original set while it runs. If the restored version no
  longer declares its own chat, that chat answers with a dormant line and runs no agent.
  An open conversation starts afresh at its next message when the chat was last held under
  a different binding (a persona, role, dependency or setting differs), and may resume
  otherwise; promise neither for a particular chat.
- Trying to `plugin_add`/`plugin_remove` the bundled plugin set yourself to "help" a rollback along
  — the owned-set swap is atomic and part of `specialist_rollback` itself; a manual edit first is
  just refused (`kind: "owned_by_specialist"`), and one attempted after is reverted by the rollback.
