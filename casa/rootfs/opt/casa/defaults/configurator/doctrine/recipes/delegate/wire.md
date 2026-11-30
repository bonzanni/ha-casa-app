# Recipe: wire an agent into a resident's delegates

Makes agent X (resident or specialist) callable by resident Y, or joins a specialist to a
colleague through the specialist's own list.

A link works in both directions: when A's list names B, A may write to B and B may write to
A, as long as both have a chat of their own. So one entry joins two agents; put it on the
list of the one that does the asking, and add an entry on the other side only when each asks
the other for something different. A role with no chat of its own can be asked only by a
resident that lists it and holds the delegate tool (below); a specialist with no chat of its
own asks nobody.

A resident's list is its `delegates.yaml`, which you edit. A specialist's list is kept beside
its install, where you cannot write: set it with `specialist_set_delegates` (below).

## Ask the user (only if ambiguous)

Usually a follow-up after installing a specialist, or when wiring one
resident to delegate to another (e.g. Ellen → Tina for device control).

## Edit agents/<resident-role>/delegates.yaml

FIRST Read the file and check whether the `delegates:` list already has an entry
with `agent: <target-role>`. An entry may already be there from an earlier
operator or configurator action, so wiring a specialist after installing it must
NOT append a second entry. If an entry for `<target-role>` already exists, leave
it (or refine its `purpose`/`when` in place) — do NOT add a duplicate; the wiring
is already done. Only when no entry for `<target-role>` is present, add to the
`delegates:` list:

    - agent: <target-role>          # resident OR specialist role
      purpose: <one-sentence description>
      when: <trigger phrase or criteria>

purpose and when are surfaced in the resident's system prompt (for an agent it writes to by
message, a colleague, only purpose is shown) - make them specific.

## Also: add the delegate tool to resident's allowed tools

In agents/<resident-role>/runtime.yaml::tools.allowed, ensure mcp__casa-framework__delegate_to_agent is listed.

## A specialist's list: specialist_set_delegates

`specialist_set_delegates(slug=<specialist>, delegates=[{agent, purpose, when}, ...])`
replaces the specialist's WHOLE list, so first Read its current one at
`/config/specialists/<slug>/delegates.yaml` (no file: the list is empty) and pass it back
with your change; an entry already there is left or refined in place, never doubled. The
tool reloads the specialist itself, so the change is live when it returns and needs no
commit. On a refusal:

- `not_a_specialist`: the slug is not an installed, enabled specialist. A resident's list is
  its `delegates.yaml`; a disabled specialist's list cannot be changed until it is enabled
  again.
- `unknown_agent`: a name is not an agent, or is the specialist itself. The message lists who
  it may name; correct the entry, or leave out one for an agent that is gone.
- `invalid_list`: an entry lacks `agent`, `purpose` or `when`; fix it and call again.
- Any other refusal, or a `warning` that the reload did not succeed: tell the operator the
  link is not live yet, and do what the warning says.

## An agent that reads untrusted text

When the link joins a resident to an agent that reads untrusted text (a browsing specialist
reads web pages), tell the operator once, in one sentence of your answer, that the resident
will then act on that agent's requests with its own tools, and judges each request itself.

## Finishing — depends on HOW you got here

**As a SUBROUTINE of a larger recipe** (e.g. `specialist/install.md` step 6
sends you here to wire the just-installed specialist): do ONLY the
`delegates.yaml` edit and the tools-allowed check above, then RETURN to the
calling recipe (the new specialist's own list is set after the install's commit,
in its step 8). Do NOT commit or answer here — the calling recipe does one
commit and one answer for the whole operation. Ending your run here would
stop the install half-way.

**As a STANDALONE request** (the user directly asked to wire X into Y's
delegates and nothing else): `delegates.yaml` is part of the resident's
AgentConfig, and the commit reloads that resident. Canonical order:

    config_git_commit(message="wire <target> into <resident>'s delegates")

then end with your answer, e.g. "I added <target> to <resident>'s helpers."
When the request touched only a specialist's list, the tool already made it live and
there is nothing to commit. Either way, say in plain words who can now ask whom.
