# Recipe: unwire an agent from a resident's delegates

The target may be a resident or a specialist — same edit either way.

## Edit agents/<resident-role>/delegates.yaml

Remove the matching entry. Leave `delegates: []` if it was the last.

## A specialist's list

Read `/config/specialists/<slug>/delegates.yaml`, then call
`specialist_set_delegates(slug=<slug>, delegates=[...])` with every entry but the one you
remove: the list you pass replaces the whole list, and an empty one removes it. The tool
reloads that specialist itself; its refusals are in `recipes/delegate/wire.md`.

## Don't forget the reverse cases

- Unwiring an INSTALLED specialist being removed: recipes/specialist/uninstall.md handles it.
- Unwiring because this resident shouldn't delegate (but another does): confirm which resident.
- A link works both ways: when the other agent's list names this one too, the two can still
  reach each other until that entry goes as well.

## Finishing — depends on HOW you got here

**As a SUBROUTINE of a larger recipe** (e.g. `specialist/uninstall.md` step 1
sends you here to unwire before removing the specialist): do ONLY the edit
steps above (the `delegates.yaml` edit, and a specialist's list where the
calling recipe asks for it), then RETURN to the calling recipe. Do NOT commit
or answer here — the calling recipe does one commit and one answer for the
whole operation. Ending your run here would stop the uninstall half-way.

**As a STANDALONE request** (the user directly asked to unwire and nothing
else): `delegates.yaml` is part of the resident's AgentConfig, and the commit
reloads that resident. Canonical order:

    config_git_commit(message="unwire <target> from <resident>'s delegates")

then end with your answer, e.g. "I removed <target> from <resident>'s helpers."
