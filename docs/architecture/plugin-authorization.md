---
last_reviewed: 2026-11-12
---

# Plugin authorization

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

What stands between a plugin's protected tools and an operator's approval: the single-use
grant a protected call consumes, the challenge that mints it, who may answer that challenge,
and what retires it. Which tools are protected, and the registry and store a plugin is
installed through, are [`plugins.md`](plugins.md).

## Mental model

**Approval is per call, not per install, and it does not survive a restart.** A protected
tool call by a resident or specialist consumes a single-use grant bound to a specific
operator, bot, chat, role, artifact, tool name and exact arguments, and it lives for the grant
TTL — the approve edit says so ("once with exactly these arguments in the next 5 minutes").
The grant store is in process memory only.

## Contracts & invariants

**INV-PLUG-004**: A protected tool call from a resident or specialist proceeds only by consuming an exact, single-use grant.

Enforced by the authorization hook, with consumption made atomic in the grant store. The
grant binds operator, bot, chat, tier-stripped role, artifact, full tool name, and a hash of
the canonical arguments — so an approval authorises one action with one argument set, not a
capability. The bot is the one the challenge is posted through, read from that endpoint when
the identity is formed: the operator's chats with two bots share a chat id, and an approval
given in one is not given in the other. Before that endpoint has a bot id, no identity is
formed, nothing is registered, and the call is denied as when its challenge cannot be
posted.

What it does not cover: unprotected plugin tools. And
"proceeds by consuming" applies to direct resident calls, ephemerally delegated
specialists, and — since #400 — specialist *engagements* (a specialist's jobs): a protected call whose
provenance is an engagement routes through the same DM authorization challenge, but its grant
additionally binds the engagement id, so an approval minted inside one engagement can never
consume a matching call in another. In a role's main, a call under a record of Casa's own —
a helper's, or one made in a turn the SDK started or between turns — is given the operator as
configured now on the record's bot and chat, with the approval addressed back to the agent
itself and the card posted at the call (`authz_grants._note_identity`;
[`role-trees.md`](role-trees.md)). Identity for the engagement path comes from the live
engagement record (its own operator DM), and on approval the challenge resumes that
engagement rather than a resident continuation. Both taps resume it — a denial dispatches its
own continuation so the engagement stops retrying, naming the refused call's tool and canonical
arguments as the approval names the approved call's (#1071: a denial refuses that call, not
the tool) — and both take the engagement's ingress
reservation at the tap's synchronous commit step, before either the approval edit or the
dispatch. That ordering matters here specifically: this arm awaits a message edit *before* it
dispatches, so without the reservation a successful completion committing during that round
trip would take the engagement terminal while the continuation still had no existence anywhere.
The edit still precedes the dispatch — the reservation makes that order harmless rather than
moving it. The card is the continuation's notice target: if the job does not accept the
continuation, or ends without reading it, the seam or the job's message journal posts one line
in reply to the card ([`engagement-inbound-disclosure.md`](engagement-inbound-disclosure.md),
INV-ENG-029), and the card itself adds no failure line, so the operator is told once. Only when
the channel does not know the engagement, and so no seam tells it, is the card corrected to say
that the agent couldn't be reached to do it and to ask again — never to retry in chat — because
that grant can serve no other caller. An
engagement that ends before the tap takes its unanswered
challenges with it (INV-PLUG-033).
[`architecture/engagement-completion-gate.md`](engagement-completion-gate.md) owns the
reservation's lifetime. A non-authorizable engagement record still denies, fail-closed,
before any grant lookup: authorizable means an active record whose origin names the
operator and their chat, and of a kind that carries an approval seam — a specialist, or a resident-hosted
plugin-job worker whose identity is additionally bound to its host role and its pinned
artifact ([`background-jobs.md`](background-jobs.md)).

A *delegated* protected call on the DM path — no engagement id, the enforcing specialist
differing from the resident that delegated — is approved back to that resident, which must
delegate again. Its delegation may still hold the specialist's slot: a sync delegation that
outlives its wait degrades to pending and keeps the slot until the run ends, so a
continuation dispatched at once would be refused `busy`. After the approval edit, the
decision's continuation therefore waits, bounded under the grant TTL
(`SpecialistLimiter.wait_until_free`, through `tools.wait_for_delegation_slot` and the scope
`_prelaunch` computes), until that scope holds no permit, and on timeout dispatches as
before; the wait reserves nothing. It waits on a coordinator-owned task, never inside the
finish hook, because the broker's global hook drain — which engagement finalization and
shutdown both await — must not wait on a specialist; the shutdown drain cuts any such wait
short and delivers at once. Raising or
reusing the challenge also records the delegation id
(`authz_grants.note_delegation_awaiting_approval`) with that challenge; the challenge's part
is taken back when its card is not shown or the challenge was retired unanswered while it
posted, whether or not the hook that recorded it is still waiting for the post. The resident turn later synthesized from that delegation's completion
notification runs at an origin no grant serves, so it takes the record once and is told not
to retry or re-delegate the action and to say nothing about approvals — the approval's own
continuation carries the action out. The record is in-process, capped and advisory: losing
it costs a confusing reply, never an unapproved call.

**A call raised in an agent's own chat is approved back to that agent.** The challenge's
target is the agent of the chat the call was raised in: a call raised behind the resident —
in a delegation she started from her chat — is the resident's, and its continuation waits for
the slot as above; a call raised in an agent's own chat, a pinned stored-call turn there
included, is that agent's, and its continuation is dispatched to it at once. The grant key
and its single-use binding are unchanged. On a pinned stored-call turn the stored-call pin runs as the admission hook's FIRST
check, so a protected tool that is not the stored call is denied before the authorization
decision — no challenge is posted for it ([`stored-call-buttons.md`](stored-call-buttons.md)).

Every challenge the coordinator raises — the protected-tool one above and the trigger,
callback, event, specialist-install and persona-install consents alike — shares the
operator's attention lane with any machine-timed question already waiting there. The lane
rule itself lives with the scheduled question in
[`scheduled-asks.md`](scheduled-asks.md) (INV-JOB-008), and the part that matters
here is one line: a challenge retires a waiting scheduled question only once its own
keyboard is on screen, so a challenge that fails to post does not cost the operator the
question that was waiting. A boot reconcile running while the challenge's post is still in
flight reads the lane the same way and restores the waiting question (INV-JOB-014).

What the operator reads is an approval card, not the request itself
([`approval-cards.md`](approval-cards.md)): a separate model writes it from the call's facts —
the requesting agent, the plugin, the tool as declared, the tool's own description and input
schema when listed, the plugin's declared summary, and the arguments — and, when it cannot
(a timeout, an error, an unusable reply), Casa posts a fallback with one labelled line per argument
(for a call with no arguments, the plugin's own description of the tool). The canonical
arguments and the full tool id are not on the card; the grant binds exactly them all the same,
and registration measures the challenge text Casa renders from them
(`render_challenge_message`), refusing an oversized one before anything is posted. The card
is written from the model's own tool arguments, so it is model text: `register_challenge`
resolves the scope before it creates the poster — a bound engagement's first, else the running
turn's (`output_boundary.resolve_scope`) — the poster admits the card under it, and posts it
as Casa's own text when neither is bound, so a challenge raised by a turn that listed an
inbound file and neither opened nor shared one carries the same Casa line as the turn's other
output ([`output-boundary.md`](output-boundary.md)). A challenge whose request settles while
its card is being written posts nothing (INV-PLUG-060).

**INV-PLUG-061**: A protected call's approval card raised on a Telegram turn whose reply goes to the chat the card is posted in is held until that reply has been sent, the turn has otherwise ended or the request has settled, for at most 20 seconds from the call; when the hold ends Casa tries to post it as soon as it is written, if the request is still open; when a card held this way is never shown and its request was not answered, Casa tries once to send one line of its own to that chat, except when the request was cancelled because Casa is stopping.

The model often writes a line and then makes the protected call in the same turn, and the
turn's reply is one send when the turn ends, so a card posted at the call landed above the
words that introduce it. `Agent.handle_message` therefore gives the scope of an ordinary
Telegram turn — one that arrived on a Telegram endpoint and sends its own final text to that
chat, not a summons answered in a group nor a line Casa writes into a role's main — the chat its reply goes to and an event
(`TurnScope.reply_chat`, `TurnScope.reply_out`), and sets the event on every way out of the
turn: the reply delivered or failed, nothing to send, a raise, a cancellation
(`agent._signals_reply_out`). The protected-tool path alone registers its challenge with
`defer_until_reply` (`ChallengeCoordinator.get_or_create`). When the scope the challenge
resolves carries an event that is not set and the same bot and chat as the card, the post
driver writes the card and then waits for the event, bounded by one deadline of
`CARD_HOLD_S` counted from the registration, so the card's own writing time is inside it. A
request that settles while its card is held — a chat reset, a timeout, Casa stopping — ends
the wait at once. The check that the request is still open comes after the wait, immediately
before the send.

The hook does not wait for a held card. For a new challenge it records the call as pending
and answers POSTED at once; for the same call made again while the held challenge is still
open it records pending and answers PENDING at once. Waiting for the post there would wait
for the turn's own reply. A repeat that finds the request already settled waits for what
became of the card, which ended its wait when the request settled, records nothing, and
forgets the delegation record it made when no card stands and nobody answered. The
same call made from a delegated child run while the launcher's card is held is answered the
same way: the launcher's turn cannot end before the child returns.

Because the hook has already answered as for a posted card, a held card that is never shown
— its send failed, or the request had settled before the send (a chat reset, a timeout) — is
the post driver's to report (`ChallengeCoordinator._card_not_shown`): it forgets every
delegation record a hook made for that card — the call that raised it and any repeat of it —
and sends one Casa notice to the card's chat, "The approval
request could not be shown — ask again." A notice that cannot be sent is logged. A card that
was posted and then retired says so itself, and a request that was answered is not a failure.
A request cancelled because Casa is stopping gets no notice: the record is forgotten and
nothing is sent.

What it does not cover: a card raised inside a delegated child run, an engagement or a job
(the child's scope carries no event and a job resolves its own scope), a turn that answers in
another chat, and every other keyboard the coordinator posts — the install, persona, trigger,
callback, event and erase consents, whose tools await the post inside the turn. Those are
posted as soon as they are written, and the hook or tool waits for the post. A turn still
working at the deadline gets its card above its reply. Between the hook's answer and the
post there is no card to tap; if Casa stops in that window, nothing was posted and no grant
exists.

Who may approve is a separate guarantee, INV-PLUG-007: read this invariant as "one
approval authorises one action" and that one as "the approver is the configured operator".

**INV-PLUG-005**: Grants exist only in process memory; a restart revokes every one of them.

There is no persistence path. Revocation additionally happens on consumption, on TTL expiry
plus a periodic sweep, on a chat reset, on role reload or removal, and on plugin update or
removal.

Trigger consent is the deliberate exception: a webhook-trigger acknowledgement is persisted
and re-validated from disk at startup, because it authorises a route rather than a call.

**INV-PLUG-007**: An authorization challenge is posted, and its grant minted, only for a turn whose sender is the configured operator; any other sender's protected call is denied outright, before any grant lookup and with no challenge.

Enforced in the authorization hook through the Telegram channel's single operator rule —
the same sender-id match that decides attribution and clearance — so the person who taps
Approve is the person the deployment names as operator, not whoever asked. Denying without
a challenge is the point: posting one would hand the requester their own approval button.

What it does not cover: with `telegram_chat_id` empty ("accept all chats") there is no
configured operator, so protected tools are denied for every sender — deliberate, and
announced by a warning at channel construction. Sender identity itself is Telegram's authentication of its user ids,
not an additional Casa-side proof.

**INV-PLUG-033**: An engagement that reaches a terminal state in this process leaves no answerable authorization challenge bound to it — its unanswered challenges are withdrawn.

Enforced by the registry's terminal observer (see
[`engagement-finalization.md`](engagement-finalization.md)): whichever path wins the
terminal transition — completion, cancellation, error — the tools layer calls
`ChallengeCoordinator.cancel_matching(engagement=…, reason="engagement_ended")` in that same
step, so no tap can commit after the transition returns; it
cancels every live challenge whose grant key carries that engagement id, and the keyboard is
retired as "withdrawn when the engagement that asked for it ended". A tap after the end
would otherwise mint a grant bound to an engagement nothing will ever resume. The empty
engagement id of the DM path is never a filter, so resident and delegated challenges are
untouched.

What it does not cover: a tap that committed before the transition — its continuation meets
a terminal record and the DM is corrected to "ask again"; an engagement that ended
in an earlier process, whose challenges a restart already dropped with every grant
(INV-PLUG-005); and challenges not bound to an engagement.

**What the operator sees of a turn whose protected call waits on an approval** (#1252). On a
resident's DM, button or setup turn, when the hook leaves a
call waiting — a POSTED deny, or a PENDING deny whose reused challenge is held for the turn's
reply and still open or whose keyboard post settled as posted — and no later call in the same
attempt consumes that grant, the operator sees the keyboard and none of the words the model
wrote after the call; the words before it are delivered, above the card when it was held for
the reply (INV-OUT-006, INV-TURN-009, INV-PLUG-061).
The hook records its decision on the turn's scope before it returns, keyed by the call's
`tool_use_id` — `pending` at the returns that leave a keyboard up or held for the reply, `consumed` at a spent grant — and the turn reads the record when that call's
result arrives, so a hook that ran before the turn's consumer had folded the text written
before the call cannot cut that text, and an approval the model acted on in the same turn
releases what it wrote ([`output-scope-properties.md`](output-scope-properties.md)). The
write never changes the hook's answer: a failure to record is logged and skipped.
DELIVERY_FAILED, INACTIVE, NOT_OPERATOR and the other denies leave no keyboard, so the model's words are the operator's only explanation and are
delivered as before. A held card is recorded as pending before it is posted: when it is then
never shown, the words after the call stay withheld and Casa's notice is the explanation.

The same holds on the paths #1207 named. When a resident's synchronous `delegate_to_agent`
returns and its specialist's call was left waiting, the operator sees none of the words the
resident wrote after the delegate's result: the child's outcome reaches the resident's turn
by delegation id ([`delegation.md`](delegation.md)), even when the CLI rewrote the delegate's
result before the turn read it (#1274), while the delegate's result is unchanged. On a
specialist job and a plugin background job, the hook runs in the engagement client's SDK
reader with the job bound (`tools.engagement_var`), so a call it leaves waiting marks the job
as waiting for the operator: the keyboard is what it showed, and the job's turn-end handler
neither nudges nor parks it while the approval is outstanding
([`background-job-session.md`](background-job-session.md), INV-BGJOB-030).

What it does not cover: a synchronous wait that degraded to pending and an async delegation
(the child's later decision reaches the resident by #1049's note path). The deny strings are
unchanged. The fallback prompts no longer offer a sentence to write after the call; the
compiled bundle a resident is served never carried one.

## Failure behavior

**A protected tool is called without an approval.** The hook denies the call and posts or
reuses an approval challenge to the operator. The retry must present identical canonical
arguments — a changed argument is a different grant.

**The engagement that raised a challenge ends before the tap.** The challenge is withdrawn
and its keyboard says so (INV-PLUG-033); nothing is resumed.

**A card held for the turn's reply cannot be shown.** When the request was not answered and
was not cancelled because Casa is stopping, Casa tries once to send one line asking the operator to ask again (a
line that cannot be sent is logged and not retried); no grant exists for that request and
nothing waits on a tap (INV-PLUG-061). The line can come before or after the turn's reply.

**A delegated call is approved while its specialist is still running.** The continuation
waits, bounded, for the specialist's delegation slot, then goes to the resident; if the slot
never frees in time it is dispatched anyway and may be refused `busy`, which the unconsumed
grant survives until its TTL.

**The authorization hook itself fails.** Any unexpected exception becomes an explicit deny;
only cancellation is re-raised. The hook fails closed.

## Extension points

**A new engagement kind that may make a protected call** must carry an approval seam and
bind its identity into the grant key, as the plugin-job worker binds its host role and
pinned artifact; until it does, its record is not authorizable and every protected call
from it is denied before any grant lookup (INV-PLUG-004).

**A new challenge the coordinator raises** shares the operator's attention lane, and so
retires a waiting scheduled question only once its own keyboard is on screen
([`scheduled-asks.md`](scheduled-asks.md), INV-JOB-008).

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/authz_grants.py::GrantKey`
- `casa/rootfs/opt/casa/authz_grants.py::GrantStore`
- `casa/rootfs/opt/casa/authz_grants.py::ChallengeCoordinator.cancel_matching`
- `casa/rootfs/opt/casa/authz_grants.py::ChallengeCoordinator.get_or_create`
- `casa/rootfs/opt/casa/authz_grants.py::ChallengeCoordinator._card_not_shown`
- `casa/rootfs/opt/casa/authz_grants.py::note_delegation_awaiting_approval`
- `casa/rootfs/opt/casa/authz_grants.py::_note_approval`
- `casa/rootfs/opt/casa/specialist_limits.py::SpecialistLimiter.wait_until_free`
- `casa/rootfs/opt/casa/tools.py::wait_for_delegation_slot`

**Tests**
- `tests/test_authz_grants.py`
- `tests/test_authz_hook.py`
- `tests/test_approval_outlives_raiser.py`
- `tests/test_pending_approval_pins.py`
- `tests/test_behind_ellen_approval.py`
- `tests/test_card_after_reply.py`

**Related**
- [`architecture/plugins.md`](../architecture/plugins.md)
- [`architecture/engagement-finalization.md`](../architecture/engagement-finalization.md)
- [`architecture/scheduled-asks.md`](../architecture/scheduled-asks.md)
- [`architecture/delegation-announcements.md`](../architecture/delegation-announcements.md)
<!-- END SOURCEMAP -->
