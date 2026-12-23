---
last_reviewed: 2026-12-23
---

# Pictures in a Telegram reply

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

The one image a Telegram rich message may carry: a picture in a strict written form, on a host
an installed plugin names. How the hosts are declared and gathered, what a draft and a refused
message do with a picture, and how the floor for media treats one. Everything else about
rich messages — the touches on the agent's Markdown, the rule that every other `![` and every
media tag shows as text, the budget and the plain-block fallback — is
[`telegram-rendering.md`](telegram-rendering.md) (INV-TG-028). How a specialist's consent and
the plugin tools disclose the hosts is [`specialist-install-consent.md`](specialist-install-consent.md)
and [`plugins.md`](plugins.md).

## Mental model

**Telegram loads an image's address itself as soon as the message is sent, so only an
address a plugin vouches for may be one.** A plugin declares the hosts its pictures come from
in its manifest (`casa.pictureHosts`). The agent learns a picture's address from a tool's
result or its instructions, and the formatting guide every Telegram agent gets
(`tg_rich.FORMAT_GUIDE`) says a picture is written `![name](address)`, only with such an
address, and that any other picture shows as text.

**The strict form leaves nothing to interpretation** (`tg_rich._PICTURE`). A picture is
`![text](https://host/path?query)`, where:

- the text is 0 to 200 characters, none of them `[`, `]`, `\`, `<`, `>`, `&`, a backtick, a
  control character or a line or paragraph separator;
- the scheme is `https`, in lower case;
- the host is ASCII letters, digits, `.` and `-`, and is compared with the approved hosts
  lower-cased, so `CARDS.example.TEST` is `cards.example.test` but a sub-domain, a longer
  name or a shorter one is another host;
- the path is optional and holds `A-Z a-z 0-9 . _ ~ / -`; the query is optional and holds
  those and `& = + , :`; `%` appears only before two hexadecimal digits;
- there is no port, user part, fragment, title, angle bracket, space or parenthesis, and the
  whole address is at most 512 characters (`_PICTURE_ADDRESS_MAX`);
- it is written inline: the reference form (`![text][label]`) is no picture as written. A
  text cut into parts has its references written inline first
  ([`telegram-rendering.md`](telegram-rendering.md)), and an image is then read in that
  inline form.

None of those characters ends, escapes or reopens a Markdown or HTML construct, so every
reader of the text, Telegram's and CommonMark's alike, reads the same address.

**The approved hosts are one set for the whole install** (`plugin_registry.picture_hosts`,
reached through `tg_rich.picture_hosts`). It is the union of the hosts declared by every
plugin the published snapshot resolves, whatever its targets, so a picture on a host one
plugin names may appear in any agent's reply. The set is read once per snapshot generation
and logged at INFO, each host with the plugins naming it, when it changes. While no snapshot
is published the set is empty, and asking for it never publishes one. An install whose
plugins name no host shows every picture as text.

**`tg_rich.prepare(markdown, hosts, as_links=False)` copies a strict picture on one of
*hosts* as written**, its text untouched (an underscore in it stays `_`); with `as_links` it
drops the `!` of a picture in text, so the picture becomes a link with the same text and
address, the text encoded as any link text is; inside a stretch copied as written (a link
destination, a bare address, a tag's attributes) the `!` goes out as `&#33;` instead. Every other `![` outside code goes out as `&#33;[` as before. A `\!`
before a strict picture is an escaped `!` and a link, so it goes out as `&#33;[`.

**A draft never shows a picture.** `tg_rich._message` builds every new message, edit and
draft; in a draft, sent again at each step of a stream, and in a message built with
`pictures=False`, each picture in text is written as a link and every other `![` outside
code as `&#33;[`, so their Markdown holds no `![`; one left in code makes the message plain blocks, which Telegram does not parse.

**A picture Telegram cannot load refuses the whole message.** Measured on a real chat: the
refusal is `RICH_MESSAGE_PHOTO_NO_MEDIA_FOUND`, and nothing of the message is sent. So a refused
Markdown message that holds a picture is tried once more with every picture written as a
link before anything else happens (INV-TG-031).

**An address carries what is written into it to its host.** Data the agent puts in the path
or the query of a picture on a named host reaches that host when Telegram loads it, and
Telegram follows a redirect from it to another host (measured). A plugin should therefore
name only hosts that serve the pictures themselves and do not redirect elsewhere.

## Contracts & invariants

**INV-TG-030**: In a rich message sent as Markdown, every `![` begins a picture in the strict form (`tg_rich._PICTURE`, address at most 512 characters) whose lower-cased host is one of the approved hosts; the Markdown of a draft, and of a message built without pictures, holds no `![`: a picture in text is written there as a link with the same text, every other `![` outside code as `&#33;[`.

Enforced in `tg_rich._encode`, which copies such a picture and writes the `!` of every other
`![` as `&#33;`, and in `tg_rich.loads_media(prepared, hosts)`, the floor `tg_rich._message`
applies: it is true when a media tag is present or when any `![` of the prepared text does
not begin a strict picture on one of *hosts*, and `_message` then sends plain paragraph
blocks. Code is never changed, so a picture quoted inside code passes only when it is itself
strict and on an approved host; in a draft, which passes no hosts to the floor, any `![` left
in code makes it plain blocks.

What it does not cover: whether the address serves a picture at all, which only Telegram's
answer tells (INV-TG-031); what a named host does with the request; and a picture Telegram
might find in a form other than `![`, which the media tags of INV-TG-028 cover.

**INV-TG-031**: When Telegram refuses, for anything but its size, a new rich message or an edit whose Markdown holds a picture, the same text goes once more built without pictures (INV-TG-030); only a refusal of that resend goes on to the plain paragraph blocks.

Enforced in `tg_rich._send_part` and `tg_rich.edit_rich`, which rebuild the text with
`_message(..., pictures=False)`. A message with no picture is not sent twice as Markdown.
The resend is logged as a warning naming the error class only.

What it does not cover: a size refusal, handled as for any text (INV-TG-026): a new message
of more than one paragraph is halved, each half built with its pictures, or with links when
it is the resend with links that was refused for its size; a single paragraph and every edit
go as plain blocks. A new message whose reply carries a quote is first sent again without the
quote, its pictures kept, as any refused message with a quote is; the resend with links
follows a refusal of that. An edit refused because the message cannot be edited or is gone
propagates at once, at either attempt.

**INV-TG-032**: The approved hosts are the union of the valid `casa.pictureHosts` declarations of every plugin the published snapshot resolves, read once per snapshot generation; an invalid declaration or an artifact that does not resolve names no host, and with no snapshot published the set is empty.

Enforced in `plugin_registry.picture_hosts`, which validates each resolved plugin's manifest
with `plugin_store.manifest_picture_hosts` and logs a warning naming the plugin when the
declaration is invalid. A store changed under the same generation is not read again.

What it does not cover: whether a declared host serves pictures, or redirects elsewhere — the
plugin's choice, disclosed to the operator at install (below).

## Failure behavior

**A declaration is invalid.** `plugin_store.manifest_picture_hosts` raises
`StoreError(reason_code="picture_hosts_invalid")`, and the declaring plugin names no host; the
plugin still installs and runs. An absent declaration names none and is no error. Valid is a
list of one to eight different host names, each written in full in lower case: at least two
labels of `a-z`, digits and `-` (a label neither starting nor ending with `-`, at most 63
characters, the name at most 253), the last label starting with a letter, so no IP address
in any spelling, and no wildcard, scheme, port, path or user part.

**A disclosure reads an invalid declaration as no host.** `plugin_store.declared_picture_hosts`
returns `()` for it. The specialist install and update consent lists `Pictures from:` per
bundled plugin that names hosts, and the card's facts carry `pictures_from`
([`specialist-install-consent.md`](specialist-install-consent.md)); `plugin_add` and
`plugin_update` results, `specialist_install_inspect` rows and the plugin status report carry
`picture_hosts`.

**Telegram refuses the message with links too.** It goes as plain paragraph blocks, as any
refused text does (INV-TG-026); when the text's code holds a picture, the resend with links is
already plain blocks, and a refusal of it is handled as a refusal of plain blocks always is:
a new message of more than one paragraph refused for its size is halved, each half built
with links, and any other refusal propagates.

## Extension points

**A new place a picture may come from** is a host a plugin names; Casa holds no list of its
own. A plugin that serves pictures declares `casa.pictureHosts` and returns full addresses in
the strict form from its tools.

**A wider form** (another character, a title, the reference form) changes `tg_rich._PICTURE`
and must keep the property the form rests on: no character in it may end, escape or reopen a
construct, so `loads_media` and Telegram read one address.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/channels/tg_rich.py::picture_hosts`
- `casa/rootfs/opt/casa/channels/tg_rich.py::loads_media`
- `casa/rootfs/opt/casa/plugin_registry.py::picture_hosts`
- `casa/rootfs/opt/casa/plugin_store.py::manifest_picture_hosts`
- `casa/rootfs/opt/casa/plugin_store.py::declared_picture_hosts`

**Tests**
- `tests/test_telegram_reply_pictures.py`
- `tests/test_picture_hosts_declaration.py`

**Related**
- [`architecture/telegram-rendering.md`](../architecture/telegram-rendering.md)
- [`architecture/plugins.md`](../architecture/plugins.md)
- [`architecture/specialist-install-consent.md`](../architecture/specialist-install-consent.md)
- [`architecture/telegram-reply-drafts.md`](../architecture/telegram-reply-drafts.md)
<!-- END SOURCEMAP -->
