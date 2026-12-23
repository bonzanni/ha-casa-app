---
last_reviewed: 2026-12-17
---

# Inbound files

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

What happens to a file the operator sends in the Telegram direct chat: the non-text message
handler, the checks a file passes, the per-role folder it is published into under
`/data/agent-inbox/`, the read grant that lets the Telegram default agent open it, the
`list_inbound_files` tool, and the retention sweep. How ordinary text messages become turns
is [`telegram.md`](telegram.md); how `share_inbound_file` passes a copy of one of these files
to a plugin is [`plugin-handoff.md`](plugin-handoff.md); how `path_scope` and the rest of an agent's hooks are built is
[`hook-resolution.md`](hook-resolution.md); the outbound media surface (`send_media`) is
[`tool-outcomes.md`](tool-outcomes.md); what a turn that listed files and opened none
says about them is [`output-boundary.md`](output-boundary.md).

## Mental model

**Arrival stores; asking reads — and a caption is asking.** A file arriving without a
caption runs no agent turn. The channel downloads it, checks it, publishes it, and puts a 👍 reaction on the
file's message — a channel action, not model output. A file it could not keep, or one whose
reaction did not go through, gets a line instead, and files sent together share one message
(below). The agent reads the file
later, in an ordinary text turn, when the operator asks: it calls `list_inbound_files` to find
the path, then opens it with the `Read` tool it already has. A caption on the file is that
asking, sent with the file: the stored file's caption becomes one ordinary turn (below). A read puts the file into the model request (a PDF becomes a document block),
which is why the size cap is set by the request, not by Telegram's download limit. A Word,
Excel or PowerPoint file is stored the same way for a plugin: `Read` cannot open it, so its
`list_inbound_files` entry, a caption turn's note and a task's file line tell the agent so and
point her to `share_inbound_file` (`agent_inbox.py::cannot_open_note`).

**Only the operator's direct chat, only a closed set of kinds.** A file is downloaded only
from the operator in the direct chat. An update from any other chat is
logged and dropped, exactly as a text message from it is; a sender who is not the operator
in the configured chat is refused. In the direct chat a document is accepted when its final filename suffix is one of `.pdf`, `.png`,
`.jpg`, `.jpeg`, `.txt`, `.md`, `.csv`, `.docx`, `.xlsx` or `.pptx`, and a photo is accepted as its largest size. Each
extension maps to a content predicate borrowed from the outbound media policies — PDF magic,
PNG/JPEG signature, decodable text, a zip signature carrying an Office package's
content-types item name — and bytes that fail it are refused as a mismatch. The
text predicate checks encoding, never structure, so a malformed `.csv` is stored as the text
file it is. Every other kind — voice, video, sticker, contact, a chat notice such as a pin,
anything Telegram adds later — gets a refusal naming what does work.

**Received bytes decide the cap, not the declared size.** The per-file cap is 8 MB
(`agent_inbox.py::CAP_BYTES`). A declared size over it is refused before any download; the
download itself counts bytes as they arrive and stops at the cap, with redirects and
decompression off. The file URL must sit under the bot's configured file endpoint: with a
self-hosted Bot API server, `getFile` can return a local path instead of a URL, and that is
refused rather than copied from Casa's own filesystem. The whole download is held in memory
under a five-minute deadline, so a hung or cancelled download leaves nothing on disk.

**Three directories per role, one of them readable.** `/data/agent-inbox/<role>/` holds
`staging/` (a `.part-*` file exists only while one upload is being published), `meta/` (one
JSON per published file carrying the operator's filename for display) and `ready/` (the
published files). All three are created `0700` at boot, before any agent is built and before
channels go live, and boot also removes whatever a crash left in `staging/`. Only `ready/` is
ever granted.

**The read grant is standing, for one agent.** The Telegram default agent — the `assistant`
resident, named once in `casa_core.py::main` for both purposes, so who receives DMs and who
may read their files cannot drift apart — resolves its hooks with `ready/` appended to every
`path_scope` readable list (`hooks.py::resolve_hooks`, `extra_readable`). The grant holds for
every turn of that agent, scheduled turns and event wakes included, not only the turn in which
the operator asked; everything under it is a file the operator chose to send that agent. Every
other agent resolves with nothing appended and keeps its own scope; a path handed to another
agent in a delegation is judged by that agent's hooks, which do not carry the grant.

**The grant is only as safe as the folder's contents.** The `path_scope` prefix check is
lexical and does not resolve links, so a link planted in `ready/` would be followed by the
read. The guarantee is therefore placed on what `ready/` may contain (INV-INBOX-001) rather
than on the prefix check — and the agent, which has no shell and no writable path there,
cannot plant anything in it.

**A full folder drops only what was already handed on.** A role holds at most 200 files or
1 GB. `share_inbound_file` marks the file it copied (`Inbox.mark_handed_on`, kept in the file's
meta). When an upload does not fit, marked files are counted out oldest first until it does
and then removed with their metas (`Inbox._make_room`); when they cannot make the room the
upload is refused and nothing is removed. The early look before a download removes nothing;
the scan that decides, the dropping and the rename happen inside one per-role lock, so two concurrent uploads cannot both pass a
check each ran alone; the file flush happens before the lock is taken and the directory flush
after it is released, so a slow disk never stalls another arrival. Every other acknowledged file is
deleted only by age: an hourly sweep removes files seven days after publication, dated from
the Casa-generated name rather than from `mtime`, so nothing can re-date one.

## A file with a caption (#1378)

A caption is the operator's instruction for the file it was written on. When the default
agent's path stores a file and the message carries a caption that is not blank, the channel
posts no line and runs one ordinary turn of the default agent
(`TelegramChannel._caption_turn`): the caption, verbatim, is the operator's message, and the
file's facts — its name, kind and size, its path in the inbox, and that the path is for the
agent's tools and not for its reply — are Casa's note on the reserved `_received_file` context
key, which rides in the Casa notes block a reply's note uses
([`telegram.md`](telegram.md)) and is stripped with it on readback. The same key
arms the turn over that file as its own ([`output-boundary.md`](output-boundary.md)). Casa decides only whether there is a caption;
what it asks — read the file, hand it to a specialist, share it with a plugin, ask back — is
the model's to judge, and nothing in code inspects the caption's words (operator ruling,
2026-10-09).

The turn is admitted exactly as a text message is: under the chat's serial lock, then the one
dispatch tail the text handler uses (`TelegramChannel._dispatch_dm_turn`) — the rate decision,
the typed-answer ask cancellation, the operator's trusted identity, the typing lease, one bus
message. The lock is taken only after the file is stored, so a download never holds the chat;
a text sent while the download runs can therefore reach the agent first, and each turn still
names only its own file. When no turn is dispatched — the rate limiter refused it, a memory
wipe's restart is under way ([`memory-wipe.md`](memory-wipe.md)), the agent's queue did not
accept it, or the dispatch failed — the file keeps its line ("Got …") and gets no 👍, since a
reaction alone would read as the request being taken up; so the operator is never left without
a reply. A dispatched turn's files get their 👍 once the turn is dispatched
(`TelegramChannel._run_claim`), one for an album as for any album. A refused upload with nothing else kept runs no turn whatever its caption. In an album Telegram
puts the caption on one message, and it is about the album: the captioned file claims its
album at arrival, before any download, the turn waits until every file of the album has
landed (`ALBUM_SETTLE_S` with no new arrival, at most `ALBUM_MAX_WAIT_S`), and then one
turn names every kept file of the album and arms it over all of them
(`TelegramChannel._run_claim`). A second caption in the same album adds its words to that
turn's message.

## Files sent together (#1379)

A stored file is acknowledged with a 👍 reaction on its own message (`TelegramChannel.react`,
the reaction `REACTION`), and draws no line; a caption's files only once its turn is
dispatched (above). Telegram shows one reaction for a whole album, and only when it sits
on the album's first message, so an album is reacted to once: when none of its files has
arrived or landed for `ALBUM_SETTLE_S`, on its lowest message id, and that one outcome
stands for every file of it (`TelegramChannel._ack_react`, `_react_album`). While a file's
reaction is under way it shows no line, so a reaction that succeeds never follows a line it
takes away. A reaction that fails is logged with its exception class, and the file falls
back to its line.
The lines — refusals, failures, and stored files with no 👍 — of files that
arrive together make ONE acknowledgement, edited as each lands
(`TelegramChannel._render_ack`, `_ack_text`). Together is decided mechanically
(`TelegramChannel._ack_join`): the same Telegram album, which keeps a message of its own
found by its album id, or a lone file within `ACK_WINDOW_S` of the chat's previous file event, up to
`ACK_MAX_FILES` files per message; a text message from the operator ends a group of lone
files (an album is one sending, so nothing comes between its files). Once a
caption's turn has taken its files, a later caption starts a turn of its own. One stored file without its reaction reads
"Got a.pdf — 1 KB. Ask me any time and I'll read it. I'll keep it 7 days.";
several read "Got 3 files: a.pdf (34 KB), b.pdf (37 KB), c.pdf (12 KB). Ask me any time and
I'll read them. I'll keep them 7 days.", followed by one line per file that was refused or
failed, prefixed with its name. Either drops the "Ask me any time" sentence when a file it
lists is one `Read` cannot open. Files a dispatched caption turn covers are her reply's and
leave the message — so a captioned album with nothing refused draws her reply alone, and a
message whose every file a turn later took over is deleted. A file whose turn was not
dispatched stays in the message as an uncaptioned one. An edit that fails sends the whole
text as a new message, and a send that fails is retried by the next file's update.

## A file for a task

A file follows the same rule as a reply. The non-text handler resolves where the file goes
before it classifies it (`TelegramChannel._file_address`), task first: a file replying to a
live task's post, or arriving after a `📎` tap on a live task's card, goes into that task, on
any bot — stored in the executor's inbox and recorded as that task's
(`agent_inbox.grant_task_file`, INV-OWN-005, [`own-voice.md`](own-voice.md)). A run reads it
through its build's standing prefix for the executor's own `ready/` (INV-FILE-002), which only a
build that carries the prefix and offers Read has; the task grant is a fallback lookup that adds
no readable path beyond that folder. Everything else
is the chat's default agent's, exactly as an unaddressed file is: a file replying to a
specialist's post that belongs to no live task, a file replying to an ended task's post, and a file arriving under an arming whose card belongs to no live task or that
has expired. The arming arms the next file, whichever way that file goes: it is spent before
the reply check, so no later file follows it
([`stored-call-buttons.md`](stored-call-buttons.md)). The files of one album go where its first
file went.

## Contracts & invariants

**INV-INBOX-001**: `ready/` holds only regular, single-link files Casa wrote under a Casa-generated name — publication creates the file exclusively without following links and checks it by descriptor before an atomic rename through a pinned directory descriptor, and the sweep removes, logging at WARN, any other entry it finds.

Every listing applies the same filter, so an entry the sweep has not reached yet is never
offered to the agent as a file. The inbox directories themselves are refused at provisioning
when one is not a real directory, so a symlinked inbox yields no inbox at all.

What it does not cover: a process running as root in the same container can write into
`ready/` directly, and in the window before the next sweep a planted link is admitted by the
lexical prefix check. This is not a sandbox against such a process.

**INV-FILE-002**: A role's hooks carry the inbound-file read grant exactly for its own `ready/` directory when that role has an inbox — the Telegram default agent and the specialists it declares as delegates — appended to every `path_scope` readable list it resolves, from the one constructor `agent_inbox.grants_for`; a specialist's delegated build takes the two inbound-file tools from the same constructor, with the framework server that exposes them; a resident's two tools stay what its own configuration lists; no role's grant reaches another role's folder, the grant never adds a writable prefix, and a role without an inbox resolves with no path appended — a specialist then has neither tool selected, and a resident whose configuration lists the tools is answered that it has no inbound files.

`staging/`, `meta/`, the role directory itself and paths that climb out of `ready/` stay
denied, as does every other path the agent could not read before — the one separate
admission, a session's own oversized tool results, is INV-MCP-012 in
[`hook-resolution.md`](hook-resolution.md) and is not part of this grant. An inbox that fails to
provision grants nothing, and files for that role are refused with the storage line, never
redirected. The configurator has no inbox and gets no grant. The tools are granted where
a specialist's permissions are decided — its allowed list and the framework server's selected
tools — not through the hook, since a specialist's tool permissions are derived separately from
its hooks (S6).

What it does not cover: the grant is standing rather than per turn, and a document once read
stays in that session's history like any other tool result — a later turn of the same
session sees its content without reading the file again.

**INV-INBOX-003**: No byte the operator sent reaches a filesystem path — a published name is `<epoch_ms>-<16 hex>.<ext>` with the extension taken from the allowlist key that matched, and the operator's filename is kept only as bounded display metadata.

Traversal sequences, separators, NUL and control characters, confusables and overlong names
are therefore structurally absent from every path, whatever the upload's filename was.

**INV-INBOX-004**: A full inbox drops only files already handed to a plugin, oldest first until the upload fits, and refuses the upload, removing nothing, when they cannot make the room; the quota check, the dropping and the publication are one critical section, and every other acknowledged file is deleted only by age, seven days after its publication.

The one other deletion is the best-effort retraction after a failed directory flush
(INV-INBOX-005), which only ever touches a file that was never acknowledged. A read racing
the seven-day boundary, or a drop for room, fails, and the agent can say so.

**INV-INBOX-005**: An upload is acknowledged only after its file and the `ready/` directory were both flushed; a failed file flush publishes nothing, and a failed directory flush yields an uncertain outcome whose reply claims neither that the file was kept nor that it was not.

A rename is atomic visibility, not durable storage, and the acknowledgement promises seven
days, so the directory flush is strict here even though the shared atomic writer's directory
flush is best-effort. After a failed directory flush Casa tries to remove what it published,
but that removal is no more certain than the rename was, which is why the reply says the
outcome is unknown rather than that nothing was kept. Display metadata is written after
publication and is best-effort: a missing display name falls back to Casa's name and is never
a failure.

**INV-FILE-006**: A non-text message in the operator's chat goes into a live task when it replies to one of that task's posts or arrives while this operator's `📎` arming of that task's card is live (INV-OWN-005); every other non-text message — a reply to a specialist's post that belongs to no live task, a reply to an ended task's post, one arriving under an arming that names no live task or has expired — takes the chat's default agent's path, byte for byte the path an unaddressed file takes, which starts a turn only for a stored file's caption (INV-FILE-004).

The address is resolved before the classification refusal, synchronously, and an arming is
consumed there whatever follows; for a file without a caption the default agent's path is
byte for byte what it is for any file, including its reply (an acknowledgement, a refusal that
says why, or the uncertainty reply). A file that goes into a task is never stored in the
default agent's inbox; what the task is told and every refusal on that path are
[`own-voice.md`](own-voice.md)'s.

What it does not cover: files
for residents other than the Telegram default agent; a `📎` arming across a restart (memory-only,
like the proposal keyboards — the next file is the default agent's).


**INV-FILE-004**: A file the default agent's path stored whose message carries a caption that is not blank starts exactly one turn of the default agent, admitted under the chat's serial lock through the text handler's own dispatch tail, whose message is the caption verbatim and whose reserved `_received_file` note names that file — and, in an album, every other file of the album that was kept — and arms the turn over them; Casa's only decision is whether a non-blank caption is present; such files draw a 👍 and no line when a turn was dispatched, and their line and no 👍 when none was; a caption with no file kept, and files without a caption, start no turn.

**INV-FILE-005**: Every non-text message on the default agent's path ends in a 👍 reaction on the stored file, a line of its chat's one acknowledgement (a refusal, a failure, or a stored file with no 👍) or a dispatched caption turn: the files of one album, or lone files arriving within `ACK_WINDOW_S` of the chat's previous file event, share one message, sent once and edited as each lands, which lists every such line no dispatched turn covers, and is deleted only when a turn covers everything it showed.

What it does not cover: the order between a caption turn and a text sent while its file was
downloading (the lock is taken after the download); a caption on a file that goes into a
live task, which is [`own-voice.md`](own-voice.md)'s (INV-FILE-006); and what the agent then
does with the file, which is the model's to judge.

## Failure behavior

**The inbox cannot be provisioned at boot** — creating it, reclaiming `staging/`, the first
sweep, or registering the hourly one. Boot continues; the role has no inbox and
therefore no read grant, no sweep is registered, and every accepted upload is answered with
"I couldn't save that one. Nothing's been kept — try sending it again."

**The download fails, times out, or is redirected.** Nothing is written; the operator is told
Telegram would not give the file and to send it again. A local path from `getFile` gets its
own refusal.

**Storage fails before publication.** The `.part` is removed and the storage refusal is sent;
`ready/` is unchanged.

**The directory flush fails after publication, or the upload fails unexpectedly.** The
uncertainty reply is sent (INV-INBOX-005, INV-FILE-006). Sending the file again is always safe: a re-send is a new file under a new
name.

**The folder is full.** Files already handed to a plugin make way for the new one; when
they cannot, the refusal says the oldest files go after seven days and offers to talk about
one already held (INV-INBOX-004).

**The sweep finds something Casa did not write.** It removes it and logs at WARN; one
failing inbox never stops the sweep of another.

## Extension points

**A new accepted kind** is one row in `agent_inbox.py::INBOUND_POLICIES`: an extension and a
content predicate that is total over bytes. The refusal wording in the channel names the
accepted kinds and must change with it. A kind the agent's `Read` cannot open needs a
consumer, which today is a plugin reached through `share_inbound_file`; leaving it out of
`agent_inbox.py::READABLE_EXTS` is what makes Casa tell the agent so, drop the read
promise from the operator's line, and leave the file out of the "hasn't opened" line.

**Another role receiving files** is a second `wire` call for that role, and with it a second
standing read grant — decide it as a grant, not as plumbing.

**Passing a file on.** `share_inbound_file` copies a listed file into the plugin handoff
folder, where for seven days any in-Casa plugin can read it and any agent that holds the
returned path can `Read` it (INV-HANDOFF-005); the inbox copy stays, marked as handed on, and its grant is unchanged. Its contract is in [`plugin-handoff.md`](plugin-handoff.md).

**Changing the retention or the caps** changes what the acknowledgement and the full-folder
refusal promise. The reply texts and the tool's description read the constants; the user-facing
app documentation spells the period out and changes with them.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/agent_inbox.py`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._on_non_text_message`
- `casa/rootfs/opt/casa/channels/telegram.py::_classify_inbound`
- `casa/rootfs/opt/casa/channels/telegram.py::_non_text_filter`
- `casa/rootfs/opt/casa/channels/telegram.py::_inbound_reply`
- `casa/rootfs/opt/casa/tools.py::list_inbound_files`
- `casa/rootfs/opt/casa/hooks.py::resolve_hooks`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._file_address`
- `casa/rootfs/opt/casa/agent_inbox.py::grants_for`
- `casa/rootfs/opt/casa/agent_inbox.py::provision_delegate_inboxes`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._caption_turn`
- `casa/rootfs/opt/casa/channels/telegram.py::caption_file_note`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._dispatch_dm_turn`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._ack_join`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._run_claim`
- `casa/rootfs/opt/casa/channels/telegram.py::TelegramChannel._render_ack`
- `casa/rootfs/opt/casa/channels/telegram.py::_ack_text`

**Tests**
- `tests/test_agent_inbox.py`
- `tests/test_inbound_files.py`
- `tests/test_caption_turn.py`
- `tests/test_file_ack_group.py`
- `tests/test_file_handoff_route.py`
- `tests/test_file_handoff_grants.py`
- `tests/test_file_handoff_inboxes.py`
- `tests/test_file_handoff_lines.py`
- `tests/test_ellen_chat_replies.py`

**Related**
- [`architecture/telegram.md`](../architecture/telegram.md)
- [`architecture/hook-resolution.md`](../architecture/hook-resolution.md)
- [`architecture/tool-outcomes.md`](../architecture/tool-outcomes.md)
- [`architecture/persistent-state.md`](../architecture/persistent-state.md)
- [`architecture/own-voice.md`](../architecture/own-voice.md)
- [`architecture/stored-call-buttons.md`](../architecture/stored-call-buttons.md)
<!-- END SOURCEMAP -->
