# Recipe: uninstall an installed specialist

1. Find all delegate references (Grep tool: pattern `<slug>` across
   `/config/agents/*/delegates.yaml`, and across `/config/specialists/*/delegates.yaml` for
   other specialists' lists) and note them — READ ONLY for now: an uninstall does NOT
   auto-unwire delegates, but nothing may be edited before the uninstall has committed (a
   cancelled erase question in step 2 must leave everything as it was).
2. `specialist_uninstall(slug=...)`. This cascades: any plugin registry entry the slug's
   install/upgrade OWNS (registry name `<slug>.<name>`) is removed automatically as part of this
   ONE call — never `plugin_remove` it yourself (it refuses an owned entry with `kind:
   "owned_by_specialist"` anyway). An OPERATOR-installed plugin that merely TARGETS the slug (its
   `targets` list names `specialist:<slug>`) is a DIFFERENT thing and is left alone — it is not
   removed, just left with a target nothing currently answers (surfaces as `pending_targets` the
   next time it is reloaded/verified).
   If a bundled plugin declares an eraser, this call first answers
   `kind: "erase_choice_pending"` and removes nothing: follow "A plugin that can
   erase its own data" in `recipes/plugin/remove.md` with
   `specialist_uninstall(slug=..., erase_data=...)` in place of `plugin_remove`.
   The specialist is uninstalled only when every bundled eraser reported its
   erasure complete; relay each report in `erase_reports` verbatim. The eraser's own results
   (`erase_choice_pending`, `erasure_running`, `erase_not_confirmed`, `erase_unavailable`) are
   handled as that section says, including the call it asks for again.
   Any other `ok: false`: skip steps 3 and 5 (edit no `delegates.yaml`, commit nothing), do
   step 4, and relay the result's `outcome` as written (when it has none, its `kind` and any `detail` it carries);
   say nothing about which version runs or is in place beyond what `outcome` says. When it has
   `compensation_failed: true`, also tell the operator that Casa must be restarted before
   this specialist is changed again.
3. Only after `ok: true` in step 2, unwire the delegate references step 1 found by applying ONLY the edit step of
   `recipes/delegate/unwire.md` (do NOT run its commit or answer — steps 5–6 below
   do that once). Remove it from every other specialist's list step 1 found too, with
   `specialist_set_delegates` as `recipes/delegate/unwire.md` describes: that list minus the
   removed specialist, or an empty list if it was the last entry. A disabled specialist's
   list cannot be changed now (the tool answers `not_a_specialist`): leave it, and name it in
   your answer in plain words, e.g. "Fido still has Alex on its list. It can be removed once
   Fido is enabled again: ask me then."
4. If the result of step 2 carries `plugin_data_note` (it does whenever step 2 cascaded
   owned plugins out) — on ANY outcome, including an `ok:false` result that
   carries no `state` at all — report it to the operator verbatim with the list in
   `plugin_data_plugins`: those plugins' CLI-managed persistent data
   (`CLAUDE_PLUGIN_DATA` — possibly stored OAuth authorizations) was NOT
   deleted and no revocation was performed AT THE PROVIDER, so a reinstall
   re-attaches. Say nothing about Casa's own grants and consents for those
   plugins: their teardown is internal and this result does not report it. Say
   "may have survived", never "survived": Casa cannot see whether those plugins
   stored anything.
   Do not restate it as a deletion or a revocation.
   The two exceptions in `recipes/plugin/remove.md` step 4 apply here too: for
   a plugin named in `plugin_data_still_used_by`, say only that its saved data
   stays because the plugins listed there for it still use it, and do not
   suggest revoking at a provider; for a plugin you know connects to no outside
   account or service, you may leave the authorization and provider part out.
   When unsure, relay the note as it is.
   If the uninstall RAISES instead of returning a result, the cascaded
   registry removals may already have committed with no envelope to carry that
   caveat. Say so: the removals may have taken effect, and if they did, the
   same survival applies — no plugin data was deleted and nothing was revoked
   at the provider. Run `plugin_list()` to see which entries are gone.
5. `config_git_commit(message="uninstall specialist <slug>")` — one commit for the uninstall and
   step 3's `delegates.yaml` edits. The removed agent has already left the live registry: it was
   gone when `specialist_uninstall` returned, and no resident advertises it any more. The commit
   records the removal and reloads what it changed, which re-reads each edited resident's
   delegate list (see `completion.md`).
6. End with your answer.

CAS blobs are NOT deleted by uninstall (retained for a possible future re-install at the same
digest, and GC sweep execution is out of this plan's scope — see Task N1d's CAS pin/reference
model).

## Common mistakes

- Unwiring delegates BEFORE the uninstall has committed — a cancelled
  erase question would leave `delegates.yaml` edited for a specialist that is still installed.
  Unwire right after the uninstall succeeds (step 3), before the commit;
  skipping it leaves a stale `delegates.yaml` entry that fails to resolve on the next delegation.
- Skipping the commit — the agent is gone from disk and from the live registry, but the
  removal and the `delegates.yaml` edits are not recorded.
- Assuming an operator-installed plugin that targeted the removed slug is gone too — it is NOT
  cascaded out; only slug-OWNED entries are. Tell the operator it survived as a `pending_targets`
  entry, and let them decide whether to retarget it or reinstall the specialist.
