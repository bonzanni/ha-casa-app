---
last_reviewed: 2026-10-03
---

# Plugin result contract and the capability broker

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

What stands between a plugin tool's result and the model: the producer-declared result
contract, the escrow broker a declared capability is deposited with, the hooks that refuse
a non-adopting plugin's tools before they run and replace a result that arrives anyway,
and how a capability reference is bound, armed, redeemed and revoked. It does not cover how
a plugin is installed or assigned ([`plugins.md`](plugins.md)), how its setup tool is
dispatched ([`plugin-setup.md`](plugin-setup.md)), nor what an agent's prose rule says
about credentials ([`personality.md`](personality.md)). The slots a tool declares it delivers — a link, a message
or a file Casa posts to the operator — are [`plugin-delivered-slots.md`](plugin-delivered-slots.md).

## Mental model

**Casa never sees a plugin tool's result on its way to the model.** The CLI talks to a
plugin's MCP server directly, and until this mechanism existed Casa's first sight of a
live capability — a sign-in link, a one-time code, a bearer token — was the model's echo
of it, on its way to the chat. The seam Casa does own is the CLI's hook protocol, and the
boundary is built there, in two halves that must be read together.

**The producer declares; Casa validates the declaration and never infers one.** A plugin
adopts the contract by declaring, in its manifest, every non-setup tool its servers
expose: each is either `safe` (the producer asserts the result carries no live capability)
or `capability` (the tool deposits each declared slot's value with Casa during the call and
returns a reference in its place). A tool may also declare which of its parameters
`consumes` a reference. The declaration is shape-validated at install, at every stored
artifact re-check and at session build, with the same per-plugin degradation the other
producer declarations get; Casa neither supplements nor infers it, the same trust boundary
the protected-tool declaration sits on.

**A plugin that has not adopted the contract has its non-setup tools refused before they
run.** Refusal before execution is what makes this fail-closed: a result that never exists
has no transcript line, no structured-output sidecar and no model-visible bytes. The exact
setup tool the plugin declares is exempt, whoever calls it, unless the plugin declares it
as a capability tool that delivers its link ([`plugin-delivered-slots.md`](plugin-delivered-slots.md)) — then it is contracted like any other
tool. Should a result for a refused tool arrive anyway, a second hook replaces it with a
withheld notice that quotes none of its bytes.

**A capability never enters the MCP result.** A conforming `capability` tool posts the
value to the broker over the internal socket, gets an opaque reference, and returns the
reference. The result the model sees, the transcript line the CLI writes and the
`structuredContent` sidecar beside it all carry the reference only. The value lives in
memory, bound to the call's grant identity — exactly whoever could consume an operator
approval for the same call — and dies with the process.

**Redemption is ticketed, by the declared consumer, once.** When the model passes a
reference to a parameter the same plugin declared as consuming it, admission arms the
reference for that one call and rewrites the argument the tool receives to
`<reference>:<ticket>`; the consumer redeems both over the internal socket. The model's own
message carries the bare reference and the transcript records that message, not the
rewritten input, so a parallel tool cannot present the ticket.

**A call that posts runs only where its agent may post.** The grant identity carries the
call's **delivery**: a task's turn copies the delivery its task was born with (from the
engagement record, or the origin's reserved `_task_delivery`), `None` included, and never
recomputes it; any other turn (the resident's own, an agent's conversation) delivers in its
own chat only when that chat's endpoint is the executing agent's own, and otherwise has none
(`resolve_grant_identity`). Admission, before the authorization decision and before anything is recorded,
refuses a call that delivers a slot or asks Casa unless its agent's own chat is open (the
resident's always is) and the call has a delivery (`surface_refusal`); the post checks again,
and nothing falls back to another chat (INV-OWN-001, [`own-voice.md`](own-voice.md)). Admission
also refuses every plugin call of an agent that is faulted (`agent_lane.FAULTS`), whatever
started the turn, except Casa's own erase turn. A delivered sign-in link is noted for the
plugin's callback (`callback_owner`).

**A slot a tool declares it delivers is posted by Casa, never returned to the model.** A
capability tool may declare one of its slots as `delivers: {slot: kind}` — a link the
operator must open, or a message or a file a specialist's plugin shows the operator — and
the same PostToolUse hook, after the structural check, posts the deposit at the call's
delivery (`GrantIdentity.delivery`) and replaces the result with a receipt, or withholds it when delivery
is not proven. The kinds, each deposit's validation, the plan a message is judged by before
its first send, the channel's part and the body-free echo the resident's conversation sees
are in [`plugin-delivered-slots.md`](plugin-delivered-slots.md) (INV-PLUG-025, -026, -028,
-045, -046); a proposal with stored-call buttons, and the pinned turn a tap on one runs, are
[`stored-call-buttons.md`](stored-call-buttons.md). Four optional result members are read there
and nowhere else: when a stored call's response is passed through — a `safe` tool's, or a
`More` tool's no-post shape — a top-level string `receipt` with a non-whitespace character in
the JSON object it returns is the sentence the operator sees as the receipt; beside such a
receipt, a `safe` tool's `next` object is the next card, posted after the receipt as a proposal
deposit (#1302); and beside both, `"in_place": true` shows that card in place of the tapped one
instead, with no receipt sent (#1339, [`stored-call-next-card.md`](stored-call-next-card.md)); and
beside a `safe` tool's receipt with no `next`, `"on_card": true` writes that receipt as the tapped
card's last line instead of a message; and beside a `safe` tool's receipt, `"not_done": true`
says the tap did not do what its button says, so the tapped card is marked `✖`, never `☑`.
None of them declares anything or changes the call's own validation or delivery.

**What this is not.** It is not an outbound scrubber on the delivery path, not taint
tracking, and not a defence against a producer that lies in its own declaration — a `safe`
tool that returns a credential, or a `capability` tool that copies the value into a field
it did not declare, is the plugin-author trust boundary the protected-tool ruling already
accepts. No executor session loads a plugin (an `executor:` target is dormant), and the
configurator's runs are built by the same builder as a delegated specialist's. A resident-hosted
background-job worker is inside it: it loads exactly its declaring plugin, and its calls
derive an identity bound to the host resident and that pinned artifact
([`background-jobs.md`](background-jobs.md)).

**The broker also serves an erase episode.** On a turn carrying Casa's `plugin_erase`
marker, the admission callback refuses every plugin tool unless the turn's own erase run
is waiting for that exact tool and the session's binding carries the artifact the
operator's Erase tap named, and the result and failure
hooks hand that eraser's outcome to the turn's own run — the result hook before the early
return a `safe` tool takes, passing the result itself on unchanged. An eraser must be
declared `safe`, so nothing here changes what the contract lets through; the rule is
INV-PLUG-038, in [`plugin-erase-episode.md`](plugin-erase-episode.md). Until the uninstall settles, the
same callback refuses the erasing plugin's tools, its setup tool included, on every other
turn (INV-PLUG-042).

**The broker also records a tool that calls Casa.** An entry may declare
`"callsCasa": true` (the literal true, never on the setup tool); the admission callback
then records the admitted call with its grant identity — denying it when there is none —
and the result and failure hooks forget it. During the call the plugin's code learns whom
it serves, requests run admission, queues a continuation and reads a delivered slot's
outcome over five more routes on the same socket
([`plugin-operator-calls.md`](plugin-operator-calls.md), INV-PLUG-051). A plugin may also
name, in `casa.driverSweep`, one `safe` tool Casa calls itself once a minute
([`plugin-continuations.md`](plugin-continuations.md)), and in `casa.stopTool` one Casa
calls directly to list and stop the work it carries on by itself
([`plugin-stop.md`](plugin-stop.md)).

**An entry may offer its tool to guests.** `"guest": true` says a friend's summons of the
specialist in a group the operator allowed — a guest run — may call the tool
([`guest-summons.md`](guest-summons.md)). Only the literal true is accepted, and never on a
`capability` tool, the setup tool, a tool that declares `callsCasa` or a protected tool: each
fails the contract as `result_contract_invalid` (INV-GUEST-008). The map carries it as
`ToolContract.guest`. On a guest run `broker_matchers` passes the run's allow-list to the
admission callback as `guest_tools`, and a plugin tool outside it is denied there first,
before a stored call's pin, the fault check or any record; on every other turn
`guest_tools` is `None` and judges nothing.

## Contracts & invariants

**INV-PLUG-017**: In a resident, delegated-specialist, specialist-engagement or plugin-job-worker session that loads a plugin, a call to a non-setup MCP tool of a plugin that has not adopted the result contract is refused before it runs by a code-registered PreToolUse hook whose reason quotes none of the call's arguments, and a result arriving for such a tool is replaced before the model sees it by a code-registered PostToolUse hook whose replacement quotes none of the result's bytes; the plugin's exact setup tool is exempt from both, and no hooks document can shed either hook.

The two hooks and the failure-event housekeeping matcher are appended in code, beside the
guards the same builders already append, whenever the session's plugin resolution is
non-empty. They are not declarable: the hooks schema still admits only `pre_tool_use`,
and a session with no plugins loads no plugin tool and gets no broker. Admission is ONE
callback that runs, in order, contract admission (the fault and capability checks first),
then the authorization decision for a
protected tool, then arming — because the SDK dispatches same-event matchers concurrently
and arming must follow the authorization decision, never race it.

What it does not cover: a plugin's setup
tool declared absent or `safe`, which passes both hooks unchanged whoever calls it, save
while its plugin is being erased (INV-PLUG-042) — the
manual re-run of a setup tool is a documented flow. A setup tool the plugin declares as a
capability delivering its link is not exempt: it takes the capability path through both
hooks (INV-PLUG-025), which is what lets a sign-in link produced at setup reach the
operator the same way a link produced by any other tool does.


**INV-PLUG-018**: A capability reference is bound to the grant identity of the call that minted it — operator, chat, enforcement role, artifact and engagement, derived by the same code the authorization hook uses — is single-use, expires after one approval-keyboard window plus one grant window, is redeemable only by a parameter a tool of the same plugin declared as consuming that slot, in a session with the same identity, through a per-call ticket the consumer receives in its rewritten input, and is purged with the artifact or role it was minted under and lost on restart.

The identity is deliberately not a subset: round after round of review found a client-bound
reference too tight (an approved continuation lands in a fresh client) and a role-and-artifact
triple too loose (a second session of the same role could redeem the first's). Binding to
exactly what a grant binds to is the rule, not a third field list. A reference that is
armed for one call and presented again by another call is re-armed for the newer one; the
older ticket dies. An in-flight call and an arm are both time-capped, because a call the
authorization hook denied or the turn cancelled produces no terminal hook event — except an
in-flight call of a role's main, which is closed instead when the helper that made it ends,
at a turn's result for the main's own calls, and when the session's client closes
([`role-trees.md`](role-trees.md)).

What it does not cover: a reference presented in a parameter the plugin did not declare as
consuming — it is passed through as the inert string it is — and the value's fate inside
the consumer plugin once redeemed.

**INV-PLUG-019**: A capability result passes to the model only when every slot the tool declares carries the reference of a deposit bound to that very call; a result missing a slot, carrying a foreign reference, or not parseable as an object is replaced and its deposits dropped.

This is a structural check on what the producer returned, and it is all Casa checks. A
deposit that names its call in the optional `tool_use_id` binds to that call of its client
alone, refused when the call is not in flight or does not provide the slot; a deposit that
names none binds to the unique in-flight capability call of its client that provides the
slot — zero or several such calls refuse the deposit. Either way a value can never attach to
the wrong call, and the deposit request itself carries no identity: the identity was stored on
the in-flight record at admission, atomically. Scope line: this holds for a producer that
keeps its declared contract; a producer that breaks it is the plugin-author trust boundary
above, and Casa claims no detection of one.

What it does not cover: a tool error. An MCP tool that raises fires the failure event, whose
input carries no result and whose output has no replacement field; the error text reaches
the model and the transcript. The housekeeping matcher closes the call and drops its
deposits. A conforming producer never places a capability in an error.

## Failure behavior

**A plugin declares no contract.** Every one of its non-setup tools is refused before it
runs, with a reason that names the contract and asks the model to tell the operator the
plugin needs updating; its setup tool still runs. There is no grace period: a permissive
window is exactly what would stop this being a boundary.

**A plugin's declaration is malformed.** At install or update the mutation is refused; a
stored artifact that carries one is excluded from resolution; at session build the plugin
is represented as not adopting and refused as above. Never a whole-role failure.

**A deposit finds no call, or two.** A deposit that names no call is refused
`no_call_in_flight` when none of its client's calls in flight provides the slot and
`ambiguous_call` when two or more do; one that names a call is refused `no_call_in_flight`
when that call is not in flight or does not provide the slot, and `bad_tool_use_id` when the
id is not a string. No reference is minted. **A slot is
deposited twice in one call.** The second deposit is refused `slot_already_deposited`; the
first keeps its reference, and a result carrying it passes.

**A call outlives the in-flight cap.** The next sweep removes the call and every reference
deposited under it; the result, if it ever arrives, finds no call and is withheld with
nothing left redeemable.

**A redemption is presented with the wrong client, a spent or expired reference, a bad
ticket, or after the consumer call has closed.** It is refused with a code; no value ever
rides on an error. Two racing redemptions of one reference release exactly one value.

**A call presents a spent or unknown reference at admission.** It is refused before it
runs, telling the model to fetch a fresh reference; a refused call leaves no in-flight
record behind, so the retry deposits and returns like any other call.

**A capability tool is called on a turn that has no grant identity** — a scheduled or
webhook turn, or an engagement whose record is not an active specialist or plugin job with
an operator origin. The call is refused before it runs, exactly as a protected tool is denied
on an unsupported origin; nothing is deposited.

**A tool errors.** The failure event fires; the error text reaches the model and the
transcript; the in-flight call is closed and its deposits dropped.

**A delivered slot's deposit is malformed, its delivery is not proven, or its reference is
presented to a consumer.** Each is in [`plugin-delivered-slots.md`](plugin-delivered-slots.md).

**A plugin is updated, removed or unassigned.** The references minted under the old
artifact, or for the unassigned role, are purged in the same lifecycle step that purges
authorization grants — after the registry mutation commits and before any reload — so an
engagement resuming from its recorded artifact path cannot redeem them.

**Casa restarts.** The store is memory-only; every reference and every in-flight call is
gone. A model holding a reference from before the restart is told it is not redeemable and
must fetch a fresh one.

## Extension points

**A new declaration field** joins the strict extractor beside the existing ones and is
re-checked on every artifact-verification path; per-plugin degradation, never inference.

**A new delivered-slot kind** is an extension of
[`plugin-delivered-slots.md`](plugin-delivered-slots.md).

**A new session builder that loads plugins** appends the broker's three matchers exactly
where it appends the authorization hook, passes the same resolution to both, and puts the
per-client id in the CLI environment it builds — the hooks and the plugin's servers must
agree on it by construction, not by lookup.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/result_broker.py`
- `casa/rootfs/opt/casa/plugin_store.py::manifest_result_contract`
- `casa/rootfs/opt/casa/plugin_grants.py::result_contract_map`
- `casa/rootfs/opt/casa/authz_grants.py::resolve_grant_identity`

**Tests**
- `tests/test_result_broker.py`
- `tests/test_result_contract.py`
- `tests/test_result_broker_redcase.py`

**Related**
- [`architecture/plugins.md`](../architecture/plugins.md)
- [`architecture/plugin-setup.md`](../architecture/plugin-setup.md)
- [`architecture/personality.md`](../architecture/personality.md)
- [`architecture/mcp-and-tools.md`](../architecture/mcp-and-tools.md)
- [`architecture/telegram.md`](../architecture/telegram.md)
- [`architecture/plugin-delivered-slots.md`](../architecture/plugin-delivered-slots.md)
<!-- END SOURCEMAP -->
