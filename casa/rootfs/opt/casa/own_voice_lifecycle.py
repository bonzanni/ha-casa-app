"""The lifecycle of an agent's own Telegram bot: offer, creation, binding,
self-setup, opening, token changes, dormancy and release.

A specialist that declares its own chat (``own_chat`` in its manifest) gets a
bot of its own, created by the operator from a link Casa posts in the
resident's chat and managed through the resident's bot. This module keeps the
record of every such bot and drives it through its phases.

Three rules shape every transition:

* **Durable before effect.** Every transition is a sequence of named phases.
  Before any external effect (a Telegram call, a 1Password write, a card
  post) the phase that names the effect is persisted, every effect is
  idempotent or reconciled by lookup, and every phase has a boot
  reconciliation that completes or rolls the transition back
  (:data:`BOOT_STEPS`). A phase stays put after a restart only to wait on a
  named condition: an unbound bot waits on the operator's answer, a
  recovering bot on a successful token fetch, and every fetch on the
  resident's bot being authorized. The token's source of truth is Telegram:
  while the resident's bot manages a bot, ``getManagedBotToken`` returns its
  current token, so a lost stored token is fetched again, never given up on.
* **Held updates leave the journal only through intake.** An update the bot
  cannot hand to a running agent yet (unbound, mid-transition, no queue for
  its agent) is appended to the bot's journal, with fsync, before Telegram
  is acknowledged. A release hands the journal's records, in arrival order,
  to the endpoint's normal intake; a record is marked released once intake
  accepted it, and a refused one keeps itself and every later record held.
  After that a message has exactly the guarantee of ordinary intake: a crash
  during a release delivers the records still in the journal again (at
  least once), and a turn lost after acceptance is lost as any other.
* **The committed declaration is truth.** A role is eligible for its own
  chat when it is installed and its committed active component declares one.
  A bound bot whose role stops being eligible holds its intake and goes
  dormant; one whose role becomes eligible again is bound again.

Persisted state: the records in ``agent-voices.json`` (one per agent, one per
bot), the held journals in ``agent-voices/held/<bot_id>.jsonl``, and each
agent's token in its own ``op`` item (``Telegram <Role>``, created once and
then edited in place) or, when no vault name and token are in effect, in
``agent-voices/tokens/<role>``. The item is in 1Password, or, on an install
without a 1Password token, in Casa's built-in secrets store, which answers the
same ``op`` commands. Before a bot is bound to a role its token is
kept in memory only and fetched again at every boot.

The Telegram side lives behind :class:`TelegramHost`, so the transitions
themselves are plain code over a host object.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus

from atomic_io import (PRIVATE, atomic_write_json, fsync_directory,
                       load_json_or_set_aside)
from channels.tg_address import AddressError, TgAddress

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Phases
# ---------------------------------------------------------------------------

SEEN = "seen"
UNBOUND = "unbound"
BINDING = "binding"
BOUND = "bound"
RECOVERING = "recovering"
DORMANT = "dormant"
RELEASING = "releasing"
RELEASED = "released"
SWITCHING = "switching"
RETIRING = "retiring"
PHASES = (SEEN, UNBOUND, BINDING, BOUND, RECOVERING, DORMANT, RELEASING, RELEASED,
          SWITCHING, RETIRING)

#: Each phase's boot reconciliation, by method name. Every phase has one; a
#: phase added without one fails the crash sweep that iterates this table.
BOOT_STEPS: dict[str, str] = {
    SEEN: "_step_seen",
    UNBOUND: "_step_unbound",
    BINDING: "_step_binding",
    BOUND: "_step_bound",
    RECOVERING: "_step_recovering",
    DORMANT: "_step_dormant",
    RELEASING: "_step_releasing",
    RELEASED: "_step_released",
    SWITCHING: "_step_switching",
    RETIRING: "_step_retiring",
}

#: The phases of a bot that is still its agent's: what an uninstall retires.
_LIVE = (BINDING, BOUND, RECOVERING, DORMANT, SWITCHING)

#: The fetch failures that establish a bot is no longer managed by the
#: resident's bot, so its record may be released: ``getManagedBotToken``
#: answering 403 Forbidden with "user is deactivated", which is what Telegram
#: answers for a managed bot its owner deleted in BotFather. The match is the
#: exception class and a case-insensitive substring of its message. Every
#: other failure keeps the bot recovering, retried with backoff: a 400 "user
#: is not a bot", a manager token that is not authorized, a network error.
RELEASE_ON: tuple[tuple[str, str], ...] = (("Forbidden", "user is deactivated"),)

ASK_NONE = "None — I'll delete it"
BOTFATHER_DELETE = "https://t.me/BotFather?start=deletebot"
COMMANDS = (("new", "Start a fresh conversation"),)
SETUP_REPLY = "Setting up this chat — I'll answer here as soon as it's ready."
TOKEN_TAG = "casa-agent-bot"
RETRY_DELAYS_S = (30.0, 60.0, 120.0, 300.0, 900.0, 1800.0, 3600.0)
_OP_TIMEOUT_S = 30
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")
USERNAME_RULES = "5–32 characters of A–Z, a–z, 0–9 and _, ending in bot"
#: The public page of a Telegram username; an existing bot's page carries a
#: ``tgme_page_title`` block, an unused username's does not.
HANDLE_PAGE = "https://t.me/{}"
_HANDLE_PROBE_TIMEOUT_S = 5
MAX_CANDIDATES = 5
#: The longest display name Telegram's ``setMyName`` takes
#: (``telegram.constants.BotNameLimit.MAX_NAME_LENGTH``).
MAX_NAME = 64


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def establishes_deletion(exc: BaseException) -> bool:
    """Whether a ``getManagedBotToken`` failure is one of :data:`RELEASE_ON`:
    an instance of the named ``telegram.error`` class whose message holds the
    text, in any case."""
    import telegram.error as tg_error
    text = str(exc).lower()
    for name, needle in RELEASE_ON:
        cls = getattr(tg_error, name, None)
        if isinstance(cls, type) and isinstance(exc, cls) and needle in text:
            return True
    return False


def token_belongs_to(token: str, bot_id: int) -> bool:
    """Whether *token* is *bot_id*'s: a bot token begins with its bot's id
    and a colon."""
    return isinstance(token, str) and token.split(":", 1)[0] == str(bot_id)


def is_unauthorized(exc: BaseException) -> bool:
    """A token Telegram does not accept (401/404 on any method)."""
    from telegram.error import InvalidToken
    return isinstance(exc, InvalidToken)


# ---------------------------------------------------------------------------
# The handle: chosen by the resident, checked here only for its form
# ---------------------------------------------------------------------------

def valid_username(name: str) -> bool:
    """Telegram's rule for a bot username: 5–32 of ``[A-Za-z0-9_]``, ending
    in ``bot`` in any case."""
    return bool(_USERNAME_RE.match(name or "")) and name.lower().endswith("bot")


def create_link(resident_username: str, name: str, username: str) -> str:
    """The link that opens Telegram's pre-filled "Create Bot" form."""
    path = f"https://t.me/newbot/{resident_username}"
    if username:
        path += f"/{username}"
    return f"{path}?name={quote_plus(name)}"


# ---------------------------------------------------------------------------
# The records
# ---------------------------------------------------------------------------

_AGENT_KEYS = {"offered_at", "offer_card", "bot_id", "chat_open_at", "label",
               "suggestion", "token_item", "handles", "change", "moved_from"}
_CHANGE_KEYS = {"new_bot", "old_bot", "old_username"}
_BOT_KEYS = {"phase", "role", "username", "name", "ask", "setup_digest",
             "created_at", "photo_set"}


def _valid_addr(v: Any) -> bool:
    if v is None:
        return True
    try:
        TgAddress.from_json(v)
    except AddressError:
        return False
    return True


def _valid_store(data: Any) -> bool:
    if not isinstance(data, dict) or set(data) != {"agents", "bots"}:
        return False
    agents, bots = data["agents"], data["bots"]
    if not isinstance(agents, dict) or not isinstance(bots, dict):
        return False
    for role, rec in agents.items():
        if not isinstance(role, str) or not isinstance(rec, dict) or set(rec) != _AGENT_KEYS:
            return False
        if not _valid_addr(rec["offer_card"]):
            return False
        if rec["bot_id"] is not None and not (
                isinstance(rec["bot_id"], int) and not isinstance(rec["bot_id"], bool)):
            return False
        handles = rec["handles"]
        if not isinstance(handles, list) or not all(isinstance(h, str) for h in handles):
            return False
        change = rec["change"]
        if change is not None and not (isinstance(change, dict) and set(change) == _CHANGE_KEYS):
            return False
    for key, rec in bots.items():
        if not (isinstance(key, str) and key.isdigit()) or not isinstance(rec, dict):
            return False
        if set(rec) != _BOT_KEYS or rec["phase"] not in PHASES:
            return False
        ask = rec["ask"]
        if ask is not None and not (
                isinstance(ask, dict) and set(ask) == {"state", "card", "rid", "candidates"}
                and ask["state"] in ("posting", "posted") and _valid_addr(ask["card"])
                and isinstance(ask["candidates"], list)):
            return False
    return True


class VoiceStore:
    """``agent-voices.json``: the agent and bot records, in memory, saved
    whole after each change (atomically, owner-only). A file that does not
    hold exactly this shape is moved aside to ``.corrupt`` and the store
    starts empty."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.agents: dict[str, dict] = {}
        self.bots: dict[int, dict] = {}
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        data = load_json_or_set_aside(self.path, _valid_store, logger)
        if data is None:
            return
        self.agents = {role: dict(rec) for role, rec in data["agents"].items()}
        self.bots = {int(key): dict(rec) for key, rec in data["bots"].items()}

    def snapshot(self) -> dict:
        return {"agents": {r: dict(a) for r, a in self.agents.items()},
                "bots": {str(b): dict(r) for b, r in self.bots.items()}}

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.path, data, mode=PRIVATE)

    async def save(self) -> None:
        async with self._lock:
            data = self.snapshot()
            await asyncio.to_thread(self._write, data)

    def agent(self, role: str, *, create: bool = False) -> "dict | None":
        rec = self.agents.get(role)
        if rec is None and create:
            rec = {"offered_at": None, "offer_card": None, "bot_id": None,
                   "chat_open_at": None, "label": role, "suggestion": None,
                   "token_item": None, "handles": [], "change": None,
                   "moved_from": None}
            self.agents[role] = rec
        return rec

    def bot_of(self, role: str) -> "tuple[int, dict] | None":
        agent = self.agents.get(role)
        bot_id = agent.get("bot_id") if agent else None
        if bot_id is None or bot_id not in self.bots:
            return None
        return bot_id, self.bots[bot_id]


# ---------------------------------------------------------------------------
# The held journal
# ---------------------------------------------------------------------------

class HeldJournal:
    """One append-only file per bot: ``{"update": <raw update>}`` lines and
    ``{"released": <update_id>}`` lines. Appends are fsynced (and the
    directory, when the file is new); a line torn by a crash is skipped, and
    the next append starts on a fresh line. The file is deleted once every
    update in it is released."""

    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)

    def path(self, bot_id: int) -> Path:
        return self.dir / f"{int(bot_id)}.jsonl"

    def _append_line(self, bot_id: int, record: dict) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.path(bot_id)
        created = not path.exists()
        line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
        try:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                line = b"\n" + line
            view = memoryview(line)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:
            fsync_directory(self.dir)

    def append(self, bot_id: int, update: dict) -> None:
        self._append_line(bot_id, {"update": update})

    def pending(self, bot_id: int) -> list[dict]:
        """The updates not yet released, in arrival order, each once."""
        try:
            raw = self.path(bot_id).read_bytes()
        except FileNotFoundError:
            return []
        updates: list[dict] = []
        seen: set[int] = set()
        released: set[int] = set()
        for line in raw.split(b"\n"):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # a line torn by a crash
            if not isinstance(rec, dict):
                continue
            if "released" in rec:
                released.add(rec["released"])
                continue
            upd = rec.get("update")
            uid = upd.get("update_id") if isinstance(upd, dict) else None
            if not isinstance(uid, int) or isinstance(uid, bool) or uid in seen:
                continue
            seen.add(uid)
            updates.append(upd)
        return [u for u in updates if u["update_id"] not in released]

    def mark_released(self, bot_id: int, update_id: int) -> None:
        self._append_line(bot_id, {"released": update_id})
        if not self.pending(bot_id):
            self.drop(bot_id)

    def drop(self, bot_id: int) -> None:
        try:
            self.path(bot_id).unlink()
        except FileNotFoundError:
            return
        fsync_directory(self.dir)


# ---------------------------------------------------------------------------
# The token store
# ---------------------------------------------------------------------------

class TokenStoreError(RuntimeError):
    """A token could not be stored; the message never carries the token."""


def item_title(role: str) -> str:
    """The 1Password item of *role*'s bot token (a simple name: an
    ``op://`` reference rejects a colon in the item segment)."""
    return f"Telegram {role[:1].upper()}{role[1:]}"


class TokenStore:
    """Each bound agent's bot token: in its own ``op`` item when a vault name
    and a token are in effect, else in a file of its own. The item is in
    1Password, or in Casa's built-in secrets store on an install without a
    1Password token, where both are always in effect.

    The item is created once and then edited in place from a template piped
    on stdin, so the token never appears in ``op``'s argv and the item id
    stays stable. When the stored id is missing the item is found by its
    title and :data:`TOKEN_TAG`; a create whose outcome is unknown (a crash,
    a timeout) is therefore reconciled by that lookup, never by deleting.
    Blocking: call it off the event loop."""

    def __init__(self, directory: Path, *, env: "dict | None" = None,
                 run: "Callable[..., Any] | None" = None) -> None:
        self.dir = Path(directory)
        self._env = env
        self._run_fn = run

    def _environ(self) -> dict:
        return os.environ if self._env is None else self._env

    def onepassword(self) -> bool:
        env = self._environ()
        return bool(env.get("ONEPASSWORD_DEFAULT_VAULT")) and bool(
            env.get("OP_SERVICE_ACCOUNT_TOKEN"))

    def _vault(self) -> str:
        return self._environ()["ONEPASSWORD_DEFAULT_VAULT"]

    def _op(self, args: list[str], stdin: "str | None" = None):
        run = self._run_fn or subprocess.run
        return run(["op", *args], input=stdin, capture_output=True, text=True,
                   timeout=_OP_TIMEOUT_S,
                   **({} if stdin is not None else {"stdin": subprocess.DEVNULL}))

    def _template(self, role: str, token: str) -> str:
        return json.dumps({
            "title": item_title(role), "category": "PASSWORD", "tags": [TOKEN_TAG],
            "fields": [{"id": "password", "type": "CONCEALED", "purpose": "PASSWORD",
                        "label": "password", "value": token}]})

    def _lookup(self, role: str) -> "str | None":
        r = self._op(["item", "list", "--vault", self._vault(), "--tags", TOKEN_TAG,
                      "--format", "json"])
        if r.returncode != 0:
            raise TokenStoreError(f"op item list failed ({r.returncode})")
        try:
            rows = json.loads(r.stdout or "[]")
        except ValueError as exc:
            raise TokenStoreError("op item list was unreadable") from exc
        title = item_title(role)
        ids = sorted(row["id"] for row in rows if isinstance(row, dict)
                     and row.get("title") == title and isinstance(row.get("id"), str)
                     and TOKEN_TAG in (row.get("tags") or []))
        return ids[0] if ids else None

    def _file(self, role: str) -> Path:
        if not role or "/" in role or role.startswith("."):
            raise TokenStoreError("not a role name")
        return self.dir / role

    def store(self, role: str, token: str, item_id: "str | None") -> "str | None":
        """Write *token* for *role*, in place. Returns the 1Password item id
        (``None`` for the file store). Raises :class:`TokenStoreError`."""
        if not self.onepassword():
            path = self._file(role)
            self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
            try:
                os.write(fd, token.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path)
            fsync_directory(self.dir)
            return None
        template = self._template(role, token)
        try:
            if item_id:
                r = self._op(["item", "edit", item_id, "--vault", self._vault(),
                              "--format", "json"], stdin=template)
                if r.returncode == 0:
                    return item_id
            found = self._lookup(role)
            if found:
                r = self._op(["item", "edit", found, "--vault", self._vault(),
                              "--format", "json"], stdin=template)
                if r.returncode != 0:
                    raise TokenStoreError(f"op item edit failed ({r.returncode})")
                return found
            try:
                r = self._op(["item", "create", "--vault", self._vault(),
                              "--format", "json", "-"], stdin=template)
            except subprocess.TimeoutExpired:
                found = self._lookup(role)
                if found:
                    return found
                raise TokenStoreError("op item create timed out") from None
            if r.returncode != 0:
                raise TokenStoreError(f"op item create failed ({r.returncode})")
            try:
                created = json.loads(r.stdout)["id"]
            except (ValueError, KeyError, TypeError):
                created = self._lookup(role)
            if not isinstance(created, str):
                raise TokenStoreError("op item create gave no item id")
            return created
        except subprocess.TimeoutExpired:
            raise TokenStoreError("op timed out") from None
        except OSError as exc:
            raise TokenStoreError(f"op did not start ({type(exc).__name__})") from None

    def delete(self, role: str, item_id: "str | None") -> None:
        """Remove *role*'s stored token: its file, or its 1Password item
        (by *item_id*, else found by title and tag). An item that is already
        gone counts as deleted. Raises :class:`TokenStoreError`."""
        if not self.onepassword():
            try:
                self._file(role).unlink()
            except FileNotFoundError:
                return
            fsync_directory(self.dir)
            return
        try:
            target = item_id or self._lookup(role)
            if not target:
                return
            r = self._op(["item", "delete", target, "--vault", self._vault()])
            if r.returncode == 0 or self._lookup(role) is None:
                return
            raise TokenStoreError(f"op item delete failed ({r.returncode})")
        except subprocess.TimeoutExpired:
            raise TokenStoreError("op timed out") from None
        except OSError as exc:
            raise TokenStoreError(f"op did not start ({type(exc).__name__})") from None

    def load(self, role: str, item_id: "str | None") -> "str | None":
        """The stored token of *role*, or ``None`` when it is missing or
        cannot be read (it is then fetched from Telegram again)."""
        try:
            if not self.onepassword():
                try:
                    return self._file(role).read_text(encoding="utf-8").strip() or None
                except FileNotFoundError:
                    return None
            target = item_id or self._lookup(role)
            if not target:
                return None
            r = self._op(["item", "get", target, "--vault", self._vault(),
                          "--fields", "label=password", "--reveal"])
            if r.returncode != 0:
                return None
            return (r.stdout or "").strip() or None
        except (TokenStoreError, OSError, subprocess.TimeoutExpired):
            return None


# ---------------------------------------------------------------------------
# The lifecycle
# ---------------------------------------------------------------------------

class Lifecycle:
    """Every own-chat bot and agent record, and the transitions between
    their phases. One per process (:func:`current`).

    Each bot has a per-bot lock that covers its intake (hold or deliver),
    every phase change and its journal release. A registry lock covers facts
    that span bots ("is this agent still waiting for one"). The order is
    always per-bot, then registry."""

    def __init__(self, *, root: "Path | str" = "/data", host: Any = None,
                 tokens: "TokenStore | None" = None,
                 retry_delays: "tuple[float, ...] | None" = RETRY_DELAYS_S) -> None:
        root = Path(root)
        self.root = root
        self.host = host if host is not None else TelegramHost()
        self.store = VoiceStore(root / "agent-voices.json")
        self.journal = HeldJournal(root / "agent-voices" / "held")
        self.tokens = tokens if tokens is not None else TokenStore(root / "agent-voices" / "tokens")
        self.retry_delays = retry_delays
        self.sleep = asyncio.sleep
        self._bot_locks: dict[int, asyncio.Lock] = {}
        self._registry_lock = asyncio.Lock()
        self._tokens: dict[int, str] = {}
        self._reconciled: set[int] = set()
        self._told_setup: set[int] = set()
        self._live_asks: set[str] = set()
        #: Bots whose agent's greeting is on its way (in memory only).
        self._greeting: set[int] = set()
        self._retry_tasks: dict[int, asyncio.Task] = {}
        self._attempts: dict[int, int] = {}
        self._tasks: set[asyncio.Task] = set()
        self._manager_down = False
        self._manager_told = False
        self._avatar_told: set[str] = set()
        self._switch_held: dict[str, list[str]] = {}

    # -- reads ------------------------------------------------------------

    def _configs(self) -> dict:
        try:
            return dict(self.host.configs() or {})
        except Exception:  # noqa: BLE001 — no registry yet means nobody is installed
            logger.debug("own chats: no installed agents readable", exc_info=True)
            return {}

    def declared(self, role: str) -> bool:
        cfg = self._configs().get(role)
        return cfg is not None and getattr(cfg, "own_chat", None) is not None

    def _label(self, role: str) -> str:
        cfg = self._configs().get(role)
        name = getattr(getattr(cfg, "character", None), "name", "") if cfg else ""
        if name:
            return name
        agent = self.store.agents.get(role)
        return (agent or {}).get("label") or role

    @staticmethod
    def _chosen_name(agent: dict) -> "str | None":
        """The display name chosen for the agent's bot, or ``None``. The
        suggestion's name is a choice only when it differs from the persona
        name recorded beside it (an offer made before a name could be chosen
        stored the persona's name there)."""
        name = (agent.get("suggestion") or {}).get("name")
        return name if name and name != agent.get("label") else None

    @staticmethod
    def _suggest(agent: dict, *, name: "str | None", username: str,
                 prefill: "str | None" = None) -> None:
        """Set the agent's suggestion. Every writer goes through here, so the
        names its Create forms opened with ("prefills", newest last) are never
        dropped: an earlier card can still be used. *prefill* adds the name a
        new form opens with."""
        prefills = list((agent.get("suggestion") or {}).get("prefills") or [])
        if prefill is not None:
            prefills = [p for p in prefills if p != prefill] + [prefill]
        agent["suggestion"] = {"name": name, "username": username,
                               "prefills": prefills[-20:]}

    def _take_typed_name(self, agent: dict, rec: dict) -> None:
        """Settle the chosen name of an offered agent whose bot *rec* was just
        created. A name the operator typed over the one its Create form was
        pre-filled with is their choice, kept as a rename through the resident
        would be. Only a bot with the current offer's handle came from one of
        this agent's forms, and a name equal to any name such a form opened
        with (as Telegram trims and cuts it) is taken as untouched; any other
        bot keeps the choice as it was. Read against the label the suggestion
        was stored beside, before that moves."""
        sugg = agent.get("suggestion")
        if not sugg:
            return
        chosen = self._chosen_name(agent)

        def norm(s: str) -> str:
            return s.strip()[:MAX_NAME].rstrip()
        typed = norm(rec.get("name") or "")
        prefills = {norm(p) for p in sugg.get("prefills") or [] if isinstance(p, str)}
        from_a_form = bool(prefills) and ((sugg.get("username") or "").lower()
                                          == (rec.get("username") or "").lower())
        if from_a_form and typed and typed not in prefills:
            chosen = typed
        self._suggest(agent, name=chosen, username=sugg.get("username") or "")

    def _display_name(self, role: str) -> str:
        """The name the bot shows: the one chosen for it, else the persona's."""
        return self._chosen_name(self.store.agents.get(role) or {}) or self._label(role)

    def _resident_name(self) -> str:
        try:
            return self.host.resident_name() or ""
        except Exception:  # noqa: BLE001
            return ""

    def _resident(self) -> str:
        return self._resident_name() or "the assistant"

    def state(self, role: str) -> str:
        found = self.store.bot_of(role)
        phase = found[1]["phase"] if found else None
        if phase == DORMANT:
            return "dormant"
        if not self.declared(role):
            return "not_declared"
        if phase != BOUND:
            return "no_bot"
        return "open" if self.store.agents[role].get("chat_open_at") else "not_open"

    def greeting_started(self, bot_id: int) -> None:
        self._greeting.add(bot_id)

    def greeting_ended(self, bot_id: int) -> None:
        self._greeting.discard(bot_id)

    def greeting_on_its_way(self, role: str) -> bool:
        """Whether *role*'s agent is saying hello in its chat right now: the
        chat opens with that hello, so its surfaces may already post."""
        found = self.store.bot_of(role)
        return bool(found) and found[0] in self._greeting

    def is_recovering(self, role: str) -> bool:
        found = self.store.bot_of(role)
        return bool(found) and found[1]["phase"] == RECOVERING

    def bot_id_for(self, role: str) -> "int | None":
        found = self.store.bot_of(role)
        return found[0] if found else None

    def link_for(self, role: str) -> "str | None":
        found = self.store.bot_of(role)
        username = found[1].get("username") if found else None
        return f"https://t.me/{username}" if username else None

    # -- small helpers ----------------------------------------------------

    def _lock(self, bot_id: int) -> asyncio.Lock:
        lock = self._bot_locks.get(bot_id)
        if lock is None:
            lock = self._bot_locks[bot_id] = asyncio.Lock()
        return lock

    def _waiting(self, role: str) -> bool:
        """*role* declares its own chat, has no bot and no pending change."""
        agent = self.store.agents.get(role)
        return self.declared(role) and (agent is None or (
            agent.get("bot_id") is None and agent.get("change") is None))

    def _waiting_roles(self) -> list[str]:
        return sorted(r for r in self._configs() if self._waiting(r))

    def _changing(self, role: str) -> bool:
        """*role* declares its own chat and has a pending change whose new
        bot does not exist yet."""
        change = (self.store.agents.get(role) or {}).get("change")
        return self.declared(role) and change is not None and change["new_bot"] is None

    def _ask_roles(self) -> list[str]:
        """Who a new bot can be for: the waiting agents, then the agents with
        a pending change (a bot created from an edited form completes the
        change once the operator picks it)."""
        return self._waiting_roles() + sorted(
            r for r in self._configs() if self._changing(r))

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _schedule_retry(self, bot_id: int, why: str) -> None:
        if self.retry_delays is None:
            logger.info("own chat bot %s: %s; retried at the next trigger", bot_id, why)
            return
        task = self._retry_tasks.get(bot_id)
        if task is not None and not task.done():
            return
        n = self._attempts.get(bot_id, 0)
        self._attempts[bot_id] = n + 1
        delay = self.retry_delays[min(n, len(self.retry_delays) - 1)]
        logger.info("own chat bot %s: %s; retrying in %.0f s", bot_id, why, delay)

        async def _retry() -> None:
            await self.sleep(delay)
            self._retry_tasks.pop(bot_id, None)
            async with self._lock(bot_id):
                await self._reconcile_locked(bot_id)

        self._retry_tasks[bot_id] = self._spawn(_retry())

    async def close(self) -> None:
        """Cancel pending retries (shutdown, tests)."""
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def _manager_unauthorized(self) -> None:
        self._manager_down = True
        if not self._manager_told:
            self._manager_told = True
            logger.error(
                "The resident's Telegram bot is not authorized: no agent bot "
                "can get its token until a valid token is set in the app "
                "options and Casa restarts")

    async def _fetch(self, bot_id: int) -> "tuple[str | None, str]":
        """``getManagedBotToken`` through the resident's bot:
        ``(token, "ok")``, ``(None, "deleted")`` for a failure in
        :data:`RELEASE_ON`, ``(None, "wait")`` while the resident's bot is
        unauthorized, ``(None, "retry")`` for anything else."""
        if self._manager_down:
            return None, "wait"
        try:
            token = await self.host.fetch_token(bot_id)
        except Exception as exc:  # noqa: BLE001 — classified below
            if establishes_deletion(exc):
                logger.warning("own chat bot %s is no longer managed: %s", bot_id,
                               type(exc).__name__)
                return None, "deleted"
            if is_unauthorized(exc):
                self._manager_unauthorized()
                return None, "wait"
            logger.warning("own chat bot %s: token fetch failed (%s)", bot_id,
                           type(exc).__name__)
            return None, "retry"
        if not isinstance(token, str) or not token:
            return None, "retry"
        self._register_secret(token)
        self._attempts.pop(bot_id, None)
        return token, "ok"

    @staticmethod
    def _register_secret(token: str) -> None:
        try:
            import log_redact
            log_redact.register_secret(token)
        except Exception:  # noqa: BLE001 — redaction is best effort
            pass

    async def _store_token(self, role: str, token: str) -> bool:
        agent = self.store.agent(role, create=True)
        try:
            item = await asyncio.to_thread(self.tokens.store, role, token,
                                           agent.get("token_item"))
        except TokenStoreError as exc:
            logger.warning("own chat %s: token not stored (%s)", role, exc)
            return False
        if item != agent.get("token_item"):
            agent["token_item"] = item
            await self.store.save()
        return True

    async def _load_token(self, role: str, bot_id: int) -> "str | None":
        """*role*'s stored token, when it is *bot_id*'s. A stored token of
        another bot is never used: the caller fetches the right one."""
        agent = self.store.agents.get(role) or {}
        token = await asyncio.to_thread(self.tokens.load, role, agent.get("token_item"))
        if not token:
            return None
        self._register_secret(token)
        if not token_belongs_to(token, bot_id):
            logger.warning("own chat %s: the stored token is not bot %s's; fetching "
                           "its own", role, bot_id)
            return None
        return token

    # -- cards ------------------------------------------------------------

    async def _edit(self, addr_json: Any, text: str,
                    buttons: "list[tuple[str, str]] | None" = None) -> None:
        if addr_json is None:
            return
        try:
            await self.host.edit_card(TgAddress.from_json(addr_json), text, buttons or [])
        except Exception:  # noqa: BLE001 — a card edit is best effort
            logger.warning("own chats: card edit failed", exc_info=True)

    async def _remember(self, role: str, text: str) -> None:
        """Casa's one line in the resident's memory for how a change of
        *role*'s chat turned out: the resident started it, but the cards and
        the operator's taps that finish it are not its turns."""
        try:
            await self.host.remember(role, text)
        except Exception:  # noqa: BLE001 — a memory line never fails the lifecycle
            logger.warning("own chat %s: the memory line was not captured", role,
                           exc_info=True)

    async def _post(self, text: str, buttons: list[tuple[str, str]]) -> "TgAddress | None":
        try:
            return await self.host.post_card(text, buttons)
        except Exception:  # noqa: BLE001
            logger.warning("own chats: card post failed", exc_info=True)
            return None

    def _bound_card(self, role: str) -> tuple[str, list[tuple[str, str]]]:
        label = self._label(role)
        agent = self.store.agents.get(role) or {}
        if agent.get("chat_open_at"):
            return f"{label}'s chat is open.", []
        found = self.store.bot_of(role)
        username = found[1].get("username") if found else ""
        which = "new chat" if agent.get("moved_from") else "chat"
        return (f"{label}'s {which} is ready: @{username}. Open it and say hi.",
                [(f"Open {label}'s chat", f"https://t.me/{username}")])

    async def _card_bound(self, role: str) -> None:
        agent = self.store.agent(role, create=True)
        text, buttons = self._bound_card(role)
        if agent.get("offer_card") is not None:
            await self._edit(agent["offer_card"], text, buttons)
            return
        addr = await self._post(text, buttons)
        if addr is not None:
            agent["offer_card"] = addr.to_json()
            await self.store.save()

    async def _mark_open(self, role: str) -> None:
        agent = self.store.agent(role, create=True)
        if agent.get("chat_open_at"):
            return
        old = agent.get("moved_from")
        agent["chat_open_at"] = _now_iso()
        agent["moved_from"] = None
        await self.store.save()
        label = self._label(role)
        if not old:
            await self._edit(agent.get("offer_card"), f"{label}'s chat is open.")
            return
        found = self.store.bot_of(role)
        new = found[1].get("username") if found else ""
        text = f"{label} has moved to @{new}. You can delete @{old} now."
        buttons = [(f"Delete @{old}", BOTFATHER_DELETE)]
        if await self._post(text, buttons) is None:
            await self._edit(agent.get("offer_card"), text, buttons)
            return
        await self._edit(agent.get("offer_card"), f"{label}'s new chat is open.")

    def _role_of(self, bot_id: int) -> "str | None":
        """The agent *bot_id* is for; ``None`` for an unknown bot and for a
        released one, which is no agent's bot any more."""
        rec = self.store.bots.get(bot_id) or {}
        return rec.get("role") if rec.get("phase") not in (RETIRING, RELEASED) else None

    def chat_opening(self, bot_id: int) -> bool:
        """Whether a turn delivered on *bot_id* now is the one that opens its
        agent's chat: the bot is its agent's and that chat has not opened yet.
        Read from the records, not :meth:`state`, which says ``no_bot`` while a
        binding releases what was held for it."""
        role = self._role_of(bot_id)
        return bool(role) and not (self.store.agents.get(role) or {}).get("chat_open_at")

    def chat_moved(self, bot_id: int) -> bool:
        """Whether *bot_id* is an agent's new bot after a handle change whose
        chat has not opened yet: its first turn opens a new chat, not a first
        one."""
        role = self._role_of(bot_id)
        agent = self.store.agents.get(role) or {} if role else {}
        return bool(agent.get("moved_from")) and not agent.get("chat_open_at")

    async def mark_open(self, bot_id: int) -> None:
        """The turn that opened *bot_id*'s chat was taken by the agent's queue
        (the operator's) or reached Telegram (the agent's greeting): the chat
        is open. Takes no lock: the endpoint calls it while a release may hold
        this bot's."""
        role = self._role_of(bot_id)
        if role:
            await self._mark_open(role)

    def _owner_of(self, username: str, *, besides: str) -> "str | None":
        """The agent other than *besides* that was ever offered *username*."""
        wanted = username.lower()
        for role, agent in sorted(self.store.agents.items()):
            if role != besides and wanted in {h.lower() for h in agent.get("handles") or []}:
                return role
        return None

    async def _handle_refusal(self, role: str, username: str) -> "dict | None":
        """Why *username* cannot be offered to *role*, or ``None``: not a bot
        username, once offered to another agent, or in use on Telegram. A
        probe that cannot complete refuses nothing."""
        if not valid_username(username):
            return {"status": "error", "kind": "invalid_handle",
                    "message": f"@{username} is not a bot username: {USERNAME_RULES}"}
        owner = self._owner_of(username, besides=role)
        if owner is not None:
            return {"status": "error", "kind": "handle_owned",
                    "message": f"@{username} was offered to {self._label(owner)} "
                               "already; choose another"}
        if await self._probe_handle(username) is True:
            return {"status": "error", "kind": "handle_taken",
                    "message": f"@{username} is already taken on Telegram; choose another"}
        return None

    async def _probe_handle(self, username: str) -> "bool | None":
        try:
            return await self.host.handle_taken(username)
        except Exception:  # noqa: BLE001 — an unknown answer never blocks
            logger.warning("own chats: the handle probe failed", exc_info=True)
            return None

    def _released_bot(self, role: str, username: str) -> "int | None":
        """The released bot of *role* whose handle is *username*, in any case
        (the newest, should there be two), unless the handle was ever offered
        to another agent: a bot *role* was moved away from, which it can be
        moved back to. A released bot of another agent is never one."""
        if self._owner_of(username, besides=role) is not None:
            return None
        wanted = username.lower()
        found = [bot_id for bot_id, rec in self.store.bots.items()
                 if rec["phase"] == RELEASED and rec.get("role") == role
                 and (rec.get("username") or "").lower() == wanted]
        return max(found) if found else None

    def _previous_handles(self, role: str) -> list[str]:
        """The handles of *role*'s released bots, oldest first."""
        return [rec["username"] for _bot_id, rec in sorted(self.store.bots.items())
                if rec["phase"] == RELEASED and rec.get("role") == role
                and rec.get("username")]

    async def check_handles(self, role: str, candidates: list[str]) -> dict:
        """What the resident needs to choose *role*'s handle: per candidate
        ``invalid_format``, ``owned_by_other``, ``used_before`` (a bot *role*
        was moved away from: offering it moves *role* back to that bot),
        ``taken``, ``probably_free`` or ``unknown`` (the probe did not
        complete), and the context: the role, its persona's name, the
        resident's own bot, the role's current and previous handles, the
        other agents' handles and Telegram's username rules."""
        candidates = [str(c) for c in candidates or []]
        if len(candidates) > MAX_CANDIDATES:
            return {"status": "error", "kind": "too_many_candidates",
                    "message": f"check at most {MAX_CANDIDATES} handles at a time"}

        async def _one(name: str) -> str:
            if not valid_username(name):
                return "invalid_format"
            if self._owner_of(name, besides=role) is not None:
                return "owned_by_other"
            if self._released_bot(role, name) is not None:
                return "used_before"
            taken = await self._probe_handle(name)
            return {True: "taken", False: "probably_free"}.get(taken, "unknown")

        verdicts = await asyncio.gather(*(_one(c) for c in candidates))
        try:
            me = await self.host.manager_me()
            resident = {"username": me.get("username") or "", "name": me.get("first_name") or ""}
        except Exception:  # noqa: BLE001 — the check still answers
            resident = None
        current = self.store.bot_of(role)
        others: list[str] = []
        for other, agent in sorted(self.store.agents.items()):
            if other == role:
                continue
            found = self.store.bot_of(other)
            if found and found[1].get("username"):
                others.append(found[1]["username"])
            pending = (agent.get("suggestion") or {}).get("username")
            if pending and (agent.get("bot_id") is None or agent.get("change") is not None):
                others.append(pending)
        unique: dict[str, str] = {}
        for handle in others:
            unique.setdefault(handle.lower(), handle)
        others = list(unique.values())
        return {"status": "checked",
                "candidates": dict(zip(candidates, verdicts)),
                "context": {"role": role, "persona_name": self._label(role),
                            "resident_bot": resident,
                            "current_handle": (current[1].get("username") or None)
                            if current else None,
                            "previous_handles": self._previous_handles(role),
                            "other_handles": others, "rules": USERNAME_RULES}}

    def _offer_no_longer_fits(self, role: str, username: str,
                              replace: bool) -> "dict | str | None":
        """Under the registry lock: why an offer checked earlier no longer
        fits, ``"claimed"`` when the new bot of *role*'s change already
        exists, or ``None``."""
        owner = self._owner_of(username, besides=role)
        if owner is not None:
            return {"status": "error", "kind": "handle_owned",
                    "message": f"@{username} was offered to {self._label(owner)} "
                               "already; choose another"}
        change = (self.store.agents.get(role) or {}).get("change")
        if replace:
            if change is not None and change["new_bot"] is not None:
                return "claimed"
            if change is None and self.store.bot_of(role) is None:
                return {"status": "error", "kind": "no_bot",
                        "message": f"{self._label(role)} has no chat of its own to replace yet"}
        elif self.store.bot_of(role) is not None:
            return {"status": "error", "kind": "being_set_up",
                    "message": f"{self._label(role)}'s chat is being set up"}
        return None

    async def post_offer(self, role: str, username: str, *, replace: bool = False) -> dict:
        """Post a new offer of *username* for *role* (the previous card, if
        any, is marked replaced). ``offered_at``, the suggestion and the
        handle's ownership are persisted before the card is posted. With
        *replace* the offer is a new bot for an agent that has one: a pending
        change records the bot it replaces, and a change already pending
        keeps that and takes the new handle."""
        if not valid_username(username):
            return {"status": "error", "kind": "invalid_handle",
                    "message": f"@{username} is not a bot username: {USERNAME_RULES}"}
        label = self._label(role)
        try:
            me = await self.host.manager_me()
        except Exception as exc:  # noqa: BLE001
            logger.warning("own chat %s: no offer, the resident's bot is not "
                           "reachable (%s)", role, type(exc).__name__)
            return {"status": "error", "kind": "delivery_failed",
                    "message": "the resident's bot is not reachable right now"}
        async with self._registry_lock:
            # The callers checked the agent's state before awaiting the probe;
            # it may have moved since, so it is checked again here, where it
            # cannot move: another agent may own the handle now, a bot may have
            # been created, or the new bot of a change may already exist.
            refusal = self._offer_no_longer_fits(role, username, replace)
            if refusal is None:
                agent = self.store.agent(role, create=True)
                previous = agent.get("offer_card")
                if username.lower() not in {h.lower() for h in agent["handles"]}:
                    agent["handles"].append(username)
                if replace and agent.get("change") is None:
                    found = self.store.bot_of(role)
                    agent["change"] = {"new_bot": None, "old_bot": agent.get("bot_id"),
                                       "old_username": found[1].get("username") or ""
                                       if found else ""}
                name = self._chosen_name(agent)
                agent.update(offered_at=_now_iso(), label=label)
                # the Create form below opens with this name (create_link)
                self._suggest(agent, name=name, username=username, prefill=name or label)
                agent["offer_card"] = None
                await self.store.save()
                change = agent.get("change")
        if refusal == "claimed":
            return await self._restart_for_switch(role)
        if refusal is not None:
            return refusal
        if previous is not None:
            await self._edit(previous, "Replaced by the offer below.")
        url = create_link(me.get("username") or "", name or label, username)
        if change is not None:
            text = (f"{label} can move to a new chat with you, replacing "
                    f"@{change['old_username']}. Tap below, then Create.")
        else:
            text = f"{label} can get a separate chat with you. Tap below, then Create."
        addr = await self._post(text, [(f"Create {label}'s chat", url)])
        if addr is None:
            return {"status": "error", "kind": "delivery_failed",
                    "message": "the offer could not be posted"}
        agent["offer_card"] = addr.to_json()
        await self.store.save()
        return {"status": "offered", "suggested_name": name or label,
                "suggested_username": username}

    # -- creation, match, ask ---------------------------------------------

    async def on_created(self, bot: dict, from_user_id: int) -> None:
        operator = self.host.operator_id()
        if operator is None or from_user_id != operator:
            logger.warning("own chats: a bot creation from someone other than "
                           "the operator was ignored")
            return
        try:
            bot_id = int(bot["id"])
        except (KeyError, TypeError, ValueError):
            logger.warning("own chats: a bot creation without a bot id was ignored")
            return
        async with self._lock(bot_id):
            if bot_id in self.store.bots:
                return  # a redelivered creation
            self.store.bots[bot_id] = {
                "phase": SEEN, "role": None,
                "username": str(bot.get("username") or ""),
                "name": str(bot.get("first_name") or ""),
                "ask": None, "setup_digest": None, "created_at": _now_iso(),
                "photo_set": False}
            await self.store.save()
            await self._step_seen(bot_id)

    async def on_updated(self, bot: dict, owner_id: int) -> None:
        operator = self.host.operator_id()
        if operator is None or owner_id != operator:
            logger.warning("own chats: a managed-bot change for another owner was ignored")
            return
        try:
            bot_id = int(bot["id"])
        except (KeyError, TypeError, ValueError):
            return
        async with self._lock(bot_id):
            rec = self.store.bots.get(bot_id)
            if rec is None or rec["phase"] not in (BOUND, DORMANT, RECOVERING):
                return  # unknown, released, or still being created
            rec["phase"] = RECOVERING
            await self.store.save()
            await self._step_recovering(bot_id)

    def _match(self, rec: dict) -> "tuple[str, str] | None":
        """The one agent whose current suggested username the bot has, in any
        case: ``(role, "first")`` for an agent still waiting for its first
        bot, ``(role, "change")`` for an agent with a pending change whose
        new bot does not exist yet. The display name is not compared: Casa
        sets it at self-setup."""
        wanted = rec["username"].lower()

        def suggested(role: str) -> bool:
            sugg = (self.store.agents.get(role) or {}).get("suggestion") or {}
            return bool(sugg.get("username")) and sugg["username"].lower() == wanted

        hits = [(role, "first") for role in self._waiting_roles() if suggested(role)]
        for role, agent in sorted(self.store.agents.items()):
            change = agent.get("change")
            if (change is not None and change["new_bot"] is None and self.declared(role)
                    and suggested(role)):
                hits.append((role, "change"))
        return hits[0] if len(hits) == 1 else None

    async def _enter_binding(self, bot_id: int, role: str) -> bool:
        """Under the registry lock: one bot per agent, never rebound."""
        rec = self.store.bots[bot_id]
        agent = self.store.agent(role, create=True)
        if agent.get("bot_id") not in (None, bot_id) or rec.get("role") not in (None, role):
            return False
        rec.update(phase=BINDING, role=role)
        agent["bot_id"] = bot_id
        # Read against the label it was stored beside, before that moves.
        self._take_typed_name(agent, rec)
        agent["label"] = self._label(role)
        await self.store.save()
        return True

    async def _match_or_ask(self, bot_id: int) -> None:
        rec = self.store.bots[bot_id]
        role = None
        switching = bound = False
        async with self._registry_lock:
            hit = self._match(rec)
            if hit is not None and hit[1] == "change":
                role, switching = hit[0], True
                rec.update(phase=SWITCHING, role=role)
                self.store.agents[role]["change"]["new_bot"] = bot_id
                self._take_typed_name(self.store.agents[role], rec)
                await self.store.save()
            elif hit is not None:
                role = hit[0]
                bound = await self._enter_binding(bot_id, role)
        if switching:
            await self._restart_for_switch(role)
            return
        if bound:
            await self._edit_ask(rec, f"@{rec['username']} is {self._label(role)}'s.")
            await self._step_binding(bot_id)
            return
        if self._manager_down:
            return  # the question goes out once the resident's bot is back
        ask = rec.get("ask")
        if ask is not None and ask["state"] == "posted" and ask["rid"] in self._live_asks:
            return  # answerable: posted by this process
        if ask is not None and ask.get("card") is not None:
            await self._edit(ask["card"], "Asked again below.")
        await self._post_ask(bot_id)

    async def _edit_ask(self, rec: dict, text: str,
                        buttons: "list[tuple[str, str]] | None" = None) -> None:
        ask = rec.get("ask")
        if ask is not None and ask.get("card") is not None:
            await self._edit(ask["card"], text, buttons)

    async def _post_ask(self, bot_id: int, exclude: tuple[str, ...] = ()) -> None:
        rec = self.store.bots[bot_id]
        candidates = [r for r in self._ask_roles() if r not in exclude]
        rid = uuid.uuid4().hex
        rec["ask"] = {"state": "posting", "card": None, "rid": rid,
                      "candidates": candidates}
        await self.store.save()
        text = (f'A new bot @{rec["username"]} ("{rec["name"]}") was just created. '
                "Which agent is it for?")
        options = [self._label(r) for r in candidates] + [ASK_NONE]

        async def _answer(idx: "int | None") -> None:
            await self.on_ask_answer(bot_id, rid, idx)

        try:
            addr = await self.host.post_ask(rid, text, options, _answer)
        except Exception:  # noqa: BLE001
            logger.warning("own chat bot %s: the question could not be posted",
                           bot_id, exc_info=True)
            addr = None
        if addr is None:
            self._schedule_retry(bot_id, "the question was not posted")
            return
        rec["ask"] = {"state": "posted", "card": addr.to_json(), "rid": rid,
                      "candidates": candidates}
        self._live_asks.add(rid)
        await self.store.save()

    async def on_ask_answer(self, bot_id: int, rid: str, idx: "int | None") -> None:
        """The operator's answer to the question about a new bot; ``None``
        when the question ended without one (it is asked again)."""
        async with self._lock(bot_id):
            rec = self.store.bots.get(bot_id)
            ask = (rec or {}).get("ask") or {}
            if rec is None or rec["phase"] != UNBOUND or ask.get("rid") != rid:
                return
            self._live_asks.discard(rid)
            if idx is None:
                await self._post_ask(bot_id)
                return
            candidates = list(ask.get("candidates") or [])
            if idx == len(candidates):
                rec["phase"] = RELEASING
                await self.store.save()
                await self._step_releasing(bot_id)
                return
            if not 0 <= idx < len(candidates):
                return
            role = candidates[idx]
            switching = ok = False
            async with self._registry_lock:
                if self._changing(role):
                    switching = True
                    rec.update(phase=SWITCHING, role=role)
                    self.store.agents[role]["change"]["new_bot"] = bot_id
                    self._take_typed_name(self.store.agents[role], rec)
                    await self.store.save()
                else:
                    ok = self._waiting(role) and await self._enter_binding(bot_id, role)
            if switching:
                await self._edit_ask(rec, f"@{rec['username']} is {self._label(role)}'s.")
                await self._restart_for_switch(role)
                return
            if ok:
                await self._edit_ask(rec, f"@{rec['username']} is {self._label(role)}'s.")
                await self._step_binding(bot_id)
                return
            other = self.store.bot_of(role)
            other_name = f"@{other[1]['username']}" if other else "a bot"
            await self._edit_ask(rec, f"{self._label(role)} already has {other_name}.")
            await self._post_ask(bot_id, exclude=(role,))

    # -- self-setup -------------------------------------------------------

    def _avatar(self, role: str, cfg: Any) -> "bytes | None":
        pack = getattr(cfg, "persona_pack", None)
        path = getattr(pack, "avatar_path", None) if pack is not None else None
        if path is None:
            return None
        try:
            data = Path(path).read_bytes()
        except OSError as exc:
            if role not in self._avatar_told:
                self._avatar_told.add(role)
                logger.warning("own chat %s: persona avatar unreadable (%s); "
                               "the bot keeps no picture", role, type(exc).__name__)
            return None
        self._avatar_told.discard(role)
        return data

    async def _self_setup(self, bot_id: int, role: str) -> bool:
        """Name the bot (the name chosen for it, else the persona's), describe
        it, set its commands, restrict it to its owner and give it the
        persona's picture — each call idempotent, each failure logged and
        retried at the next trigger. Runs when the digest of the values it
        applies differs from the one last applied. Whether the bot now has
        them all."""
        cfg = self._configs().get(role)
        own = getattr(cfg, "own_chat", None)
        if own is None:
            return False
        rec = self.store.bots[bot_id]
        photo = self._avatar(role, cfg)
        name = self._display_name(role)
        digest = hashlib.sha256(json.dumps([
            name, own.description, own.short_description, list(COMMANDS), "owner-only",
            hashlib.sha256(photo).hexdigest() if photo is not None else None,
        ]).encode("utf-8")).hexdigest()
        if rec.get("setup_digest") == digest:
            return True
        token = self._tokens.get(bot_id)
        if token is None:
            return False
        ok = True
        calls = (
            ("name", lambda: self.host.set_name(token, name)),
            ("description", lambda: self.host.set_description(token, own.description)),
            ("short description",
             lambda: self.host.set_short_description(token, own.short_description)),
            ("commands", lambda: self.host.set_commands(token, list(COMMANDS))),
            ("access", lambda: self.host.restrict_access(bot_id)),
        )
        for what, call in calls:
            try:
                await call()
            except Exception as exc:  # noqa: BLE001 — retried at the next trigger
                ok = False
                logger.warning("own chat %s: bot %s not set (%s)", role, what,
                               type(exc).__name__)
        if photo is not None:
            try:
                await self.host.set_photo(token, photo)
                rec["photo_set"] = True
            except Exception as exc:  # noqa: BLE001 — no picture, binding goes on
                logger.warning("own chat %s: the persona's picture was refused (%s); "
                               "the bot keeps no picture", role, type(exc).__name__)
        elif rec.get("photo_set"):
            try:
                await self.host.remove_photo(token)
                rec["photo_set"] = False
            except Exception as exc:  # noqa: BLE001
                logger.warning("own chat %s: old picture not removed (%s)", role,
                               type(exc).__name__)
        # A partly applied setup forgets the last digest: the values it did
        # apply may differ from the ones that digest describes.
        rec["setup_digest"] = digest if ok else None
        await self.store.save()
        return ok

    # -- endpoint, release, intake ----------------------------------------

    async def _start(self, bot_id: int, token: str, role: "str | None") -> bool:
        try:
            await self.host.start_endpoint(bot_id, token, role)
        except Exception:  # noqa: BLE001
            logger.warning("own chat bot %s: endpoint not started", bot_id, exc_info=True)
            return False
        return True

    def _is_operator_message(self, update: dict) -> bool:
        msg = update.get("message") if isinstance(update, dict) else None
        sender = (msg or {}).get("from") or {}
        return msg is not None and sender.get("id") == self.host.operator_id()

    async def _release_locked(self, bot_id: int) -> None:
        """Hand the bot's held updates, in order, to its endpoint's normal
        intake. A refused one keeps itself and every later one held. The
        endpoint's turn opens the chat (:meth:`mark_open`), never the release."""
        for update in await asyncio.to_thread(self.journal.pending, bot_id):
            try:
                outcome = await self.host.release_update(bot_id, update)
            except Exception:  # noqa: BLE001 — stays held for the next trigger
                logger.warning("own chat bot %s: a held update was not released",
                               bot_id, exc_info=True)
                return
            if outcome != "accepted":
                return
            await asyncio.to_thread(self.journal.mark_released, bot_id, update["update_id"])

    async def _dormant_replies(self, bot_id: int) -> None:
        for update in await asyncio.to_thread(self.journal.pending, bot_id):
            if self._is_operator_message(update):
                await self._notify(bot_id, self._dormant_text(bot_id))
        await asyncio.to_thread(self.journal.drop, bot_id)

    def _dormant_text(self, bot_id: int) -> str:
        role = self.store.bots[bot_id].get("role") or ""
        label = self._label(role)
        if role in self._configs():
            return f"{label} no longer has a separate chat — talk to {self._resident()}."
        return f"{label} isn't installed right now."

    async def _notify(self, bot_id: int, text: str) -> None:
        try:
            await self.host.notify(bot_id, text)
        except Exception:  # noqa: BLE001
            logger.warning("own chat bot %s: reply not sent", bot_id, exc_info=True)

    async def intake(self, bot_id: int, update: dict) -> str:
        """What the endpoint does with *update*: ``"deliver"`` it through
        its normal intake; ``"held"`` — it is journaled (or, for a released
        bot, ignored) and acknowledged; ``"dormant_reply"`` — the endpoint
        answers with the dormant line and does nothing else. An agent with no
        registered queue is never ``"deliver"``, so an endpoint whose delivery
        found no queue may ask again and gets ``"held"``."""
        async with self._lock(bot_id):
            rec = self.store.bots.get(bot_id)
            if rec is None or rec["phase"] in (RELEASING, RELEASED, RETIRING):
                return "held"
            if rec["phase"] == DORMANT:
                return "dormant_reply"   # the endpoint sends the dormant line
            role = rec.get("role")
            deliverable = (rec["phase"] == BOUND and bot_id in self._reconciled
                           and role is not None and self.declared(role)
                           and self.host.queue_registered(role))
            if not deliverable or self.journal.pending(bot_id):
                await asyncio.to_thread(self.journal.append, bot_id, update)
                if rec["phase"] in (SEEN, UNBOUND, SWITCHING) and bot_id not in self._told_setup:
                    self._told_setup.add(bot_id)
                    await self._notify(bot_id, SETUP_REPLY)
                if deliverable:
                    await self._release_locked(bot_id)
                return "held"
            return "deliver"

    # -- the phases -------------------------------------------------------

    async def _reconcile_locked(self, bot_id: int) -> None:
        rec = self.store.bots.get(bot_id)
        if rec is None:
            return
        await getattr(self, BOOT_STEPS[rec["phase"]])(bot_id)

    async def _token_for(self, bot_id: int) -> "tuple[str | None, str]":
        token = self._tokens.get(bot_id)
        if token:
            return token, "ok"
        token, outcome = await self._fetch(bot_id)
        if token:
            self._tokens[bot_id] = token
        return token, outcome

    async def _step_seen(self, bot_id: int) -> None:
        token, outcome = await self._fetch(bot_id)
        if token is None:
            if outcome != "wait":
                self._schedule_retry(bot_id, "token not fetched")
            return
        self._tokens[bot_id] = token
        self.store.bots[bot_id]["phase"] = UNBOUND
        await self.store.save()
        await self._start(bot_id, token, None)
        await self._match_or_ask(bot_id)

    async def _step_unbound(self, bot_id: int) -> None:
        token, outcome = await self._token_for(bot_id)
        if token is not None:
            await self._start(bot_id, token, None)
        elif outcome != "wait":
            self._schedule_retry(bot_id, "token not fetched")
        await self._match_or_ask(bot_id)

    async def _step_binding(self, bot_id: int) -> None:
        rec = self.store.bots[bot_id]
        role = rec["role"]
        if not self.declared(role):
            rec["phase"] = DORMANT
            await self.store.save()
            await self._step_dormant(bot_id)
            return
        token, outcome = await self._token_for(bot_id)
        if token is None:
            if outcome == "deleted":
                rec["phase"] = RECOVERING
                await self.store.save()
                await self._step_recovering(bot_id)
            elif outcome != "wait":
                self._schedule_retry(bot_id, "token not fetched")
            return
        if not await self._store_token(role, token):
            self._schedule_retry(bot_id, "token not stored")
            return
        await self._self_setup(bot_id, role)
        if not await self._start(bot_id, token, role):
            self._schedule_retry(bot_id, "endpoint not started")
            return
        self._reconciled.add(bot_id)
        await self._release_locked(bot_id)
        await self._card_bound(role)
        # Before the phase is saved: a crash in between repeats the line at
        # the next boot rather than losing it.
        moved_from = (self.store.agents.get(role) or {}).get("moved_from")
        label = self._label(role)
        await self._remember(role, f"{label}'s chat moved from @{moved_from} to "
                                   f"@{rec['username']}." if moved_from else
                                   f"{label}'s chat is set up: @{rec['username']}.")
        rec["phase"] = BOUND
        await self.store.save()
        self._bound(bot_id)
        self._speak_first(bot_id)

    def _bound(self, bot_id: int) -> None:
        """The bot is published as bound. Its endpoint, already up, may have
        found its agent's chat not open yet when it first came up: it looks
        again whether its agent is to be asked to carry on after Casa
        started (once at most)."""
        ep = self.host.endpoint(bot_id)
        if ep is not None:
            ep.ask_agent_to_carry_on()

    def _speak_first(self, bot_id: int) -> None:
        """A bot just bound: its agent says hello by itself, unless its chat
        is open by now (a held message released above opened it) — the
        endpoint reads that, under the chat's lock. Spawned, never awaited
        here: that lock is taken before this bot's by a message handed back to
        the intake. One attempt; a greeting Telegram refuses (the operator
        never pressed Start) leaves the chat to his first message."""
        async def _greet() -> None:
            try:
                await self.host.speak_first(bot_id)
            except Exception:  # noqa: BLE001 — the operator's first message still opens
                logger.warning("own chat bot %s: the greeting was not started", bot_id,
                               exc_info=True)
        self._spawn(_greet())

    async def _step_bound(self, bot_id: int) -> None:
        rec = self.store.bots[bot_id]
        role = rec["role"]
        if not self.declared(role):
            await self._go_dormant(bot_id)
            return
        token = self._tokens.get(bot_id) or await self._load_token(role, bot_id)
        if token is None:
            token, outcome = await self._fetch(bot_id)
            if token is None:
                rec["phase"] = RECOVERING
                await self.store.save()
                if outcome == "deleted":
                    await self._step_recovering(bot_id)
                elif outcome != "wait":
                    self._schedule_retry(bot_id, "token not fetched")
                return
            if not await self._store_token(role, token):
                self._schedule_retry(bot_id, "token not stored")
        if await self.host.probe(token) == "unauthorized":
            rec["phase"] = RECOVERING
            await self.store.save()
            await self._step_recovering(bot_id)
            return
        self._tokens[bot_id] = token
        await self._start(bot_id, token, role)
        await self._self_setup(bot_id, role)
        self._reconciled.add(bot_id)
        await self._release_locked(bot_id)
        agent = self.store.agents.get(role) or {}
        if agent.get("offer_card") is None and not agent.get("chat_open_at"):
            await self._card_bound(role)    # its ready card was never posted

    async def _go_dormant(self, bot_id: int) -> None:
        """Hold first (the endpoint keeps no agent), then ``dormant``."""
        self._reconciled.discard(bot_id)
        token = self._tokens.get(bot_id)
        if token is not None:
            await self._start(bot_id, token, None)
        self.store.bots[bot_id]["phase"] = DORMANT
        await self.store.save()
        await self._step_dormant(bot_id)

    async def _step_recovering(self, bot_id: int) -> None:
        rec = self.store.bots[bot_id]
        token, outcome = await self._fetch(bot_id)
        if outcome == "deleted":
            rec["phase"] = RELEASING
            await self.store.save()
            await self._step_releasing(bot_id)
            return
        if token is None:
            if outcome != "wait":
                self._schedule_retry(bot_id, "token not fetched")
            return
        if await self.host.probe(token) == "unauthorized":
            self._schedule_retry(bot_id, "the fetched token is not accepted")
            return
        role = rec["role"]
        if (await self._load_token(role, bot_id) != token
                and not await self._store_token(role, token)):
            self._schedule_retry(bot_id, "token not stored")
            return
        self._tokens[bot_id] = token
        if self.declared(role):
            await self._start(bot_id, token, role)
            rec["phase"] = BOUND
            await self.store.save()
            self._bound(bot_id)
            await self._self_setup(bot_id, role)
            self._reconciled.add(bot_id)
            await self._release_locked(bot_id)
        else:
            await self._start(bot_id, token, None)
            rec["phase"] = DORMANT
            await self.store.save()
            await self._dormant_replies(bot_id)

    async def _step_dormant(self, bot_id: int) -> None:
        rec = self.store.bots[bot_id]
        role = rec["role"]
        if self.declared(role):
            rec["phase"] = BINDING
            await self.store.save()
            await self._step_binding(bot_id)
            return
        self._reconciled.discard(bot_id)
        token = self._tokens.get(bot_id) or await self._load_token(role, bot_id)
        if token is None:
            token, outcome = await self._fetch(bot_id)
            if token is None:
                if outcome == "deleted":
                    rec["phase"] = RECOVERING
                    await self.store.save()
                    await self._step_recovering(bot_id)
                elif outcome != "wait":
                    self._schedule_retry(bot_id, "token not fetched")
                return
        if await self.host.probe(token) == "unauthorized":
            rec["phase"] = RECOVERING
            await self.store.save()
            await self._step_recovering(bot_id)
            return
        self._tokens[bot_id] = token
        await self._start(bot_id, token, None)
        await self._dormant_replies(bot_id)

    async def _step_releasing(self, bot_id: int) -> None:
        rec = self.store.bots[bot_id]
        try:
            await self.host.stop_endpoint(bot_id)
        except Exception:  # noqa: BLE001
            logger.warning("own chat bot %s: endpoint not stopped", bot_id, exc_info=True)
        await asyncio.to_thread(self.journal.drop, bot_id)
        self._tokens.pop(bot_id, None)
        self._reconciled.discard(bot_id)
        role = rec.get("role")
        if role is None:
            await self._edit_ask(rec, f"@{rec['username']} is not used. Delete it in BotFather.",
                                 [("Delete it in BotFather", BOTFATHER_DELETE)])
        else:
            agent = self.store.agent(role, create=True)
            if agent.get("bot_id") == bot_id:
                agent["bot_id"] = None
                agent["chat_open_at"] = None
            change = agent.get("change")
            if change is not None and change["old_bot"] == bot_id:
                # The bot a pending change replaces is gone: the next bot is
                # a first bot, and no card names the deleted one.
                if change["new_bot"] is None:
                    agent["change"] = None
                else:
                    change.update(old_bot=None, old_username="")
            # The card becomes the deletion notice: no offer stands on it now.
            agent["offered_at"] = None
            await self._edit(agent.get("offer_card"),
                             f"{self._label(role)}'s chat was deleted — ask "
                             f"{self._resident()} for a new one.")
        rec["phase"] = RELEASED
        await self.store.save()

    async def _step_released(self, bot_id: int) -> None:
        return

    async def _step_switching(self, bot_id: int) -> None:
        """A new bot waiting for the restart that moves its agent to it: its
        endpoint holds what it receives, and it is never bound here."""
        token, outcome = await self._token_for(bot_id)
        if token is not None:
            await self._start(bot_id, token, None)
        elif outcome != "wait":
            self._schedule_retry(bot_id, "token not fetched")

    async def _step_retiring(self, bot_id: int) -> None:
        """An uninstall retires its agent's bot: the endpoint stops, the held
        updates and the stored token go, the agent has no bot, and a card
        offers the bot's deletion in BotFather. The record stays, ``released``
        and set up afresh should it ever be used again. A token that cannot be
        deleted keeps the bot ``retiring``, retried with backoff."""
        rec = self.store.bots[bot_id]
        role = rec["role"]
        try:
            await self.host.stop_endpoint(bot_id)
        except Exception:  # noqa: BLE001
            logger.warning("own chat bot %s: endpoint not stopped", bot_id, exc_info=True)
        await asyncio.to_thread(self.journal.drop, bot_id)
        self._tokens.pop(bot_id, None)
        self._reconciled.discard(bot_id)
        agent = self.store.agent(role, create=True)
        if agent.get("bot_id") == bot_id:
            try:
                await asyncio.to_thread(self.tokens.delete, role, agent.get("token_item"))
            except TokenStoreError as exc:
                logger.warning("own chat %s: the bot's token was not deleted (%s)", role, exc)
                self._schedule_retry(bot_id, "token not deleted")
                return
            agent.update(bot_id=None, chat_open_at=None, moved_from=None, token_item=None,
                         offer_card=None)
        rec["setup_digest"] = None
        await self.store.save()
        username = rec.get("username") or ""
        await self._post(f"{self._label(role)} was uninstalled, so @{username} is no "
                         "longer used. You can delete it now.",
                         [(f"Delete @{username}", BOTFATHER_DELETE)])
        rec["phase"] = RELEASED
        await self.store.save()
        logger.info("own chat %s: bot %s released by the uninstall", role, bot_id)

    # -- triggers ---------------------------------------------------------

    async def apply_switches(self) -> None:
        """Move each agent whose new bot exists to it. Runs at boot before
        any channel, endpoint or worker exists, and reads only Casa's records
        and the token store: no Telegram call, no card.

        A switch stays pending while a durable record still waits on the old
        bot (the card says so once the channels are up). Otherwise the old
        bot is retired — its held updates and stored token go, and its
        record stays, ``released``, so the agent can be moved back to it —
        and the new one is handed to the ordinary binding. Every step is
        persisted and idempotent, so a crash anywhere re-runs from what is on
        disk."""
        self._switch_held.clear()
        for role in sorted(self.store.agents):
            agent = self.store.agents[role]
            change = agent.get("change")
            if change is None or change["new_bot"] is None:
                continue
            old_bot, new_bot = change["old_bot"], change["new_bot"]
            old_rec = self.store.bots.get(old_bot) if old_bot is not None else None
            if old_rec is not None and old_rec["phase"] != RELEASED:
                items = list(self.host.open_items(role, old_bot, True) or [])
                if items:
                    self._switch_held[role] = items
                    logger.info("own chat %s: the move to a new bot waits; still open "
                                "on the old one: %s", role, ", ".join(items))
                    continue
            if old_rec is not None:
                # Set up afresh should the agent ever move back to it.
                old_rec.update(phase=RELEASED, setup_digest=None)
            if old_bot is not None:
                if agent.get("bot_id") == old_bot:
                    agent["bot_id"] = None
                    agent["chat_open_at"] = None
            agent["moved_from"] = change["old_username"]
            # The new chat's cards are new messages: the offer card is far up
            # the resident's chat by now, and an edit there goes unnoticed.
            agent["offer_card"] = None
            await self.store.save()
            if old_bot is not None:
                await asyncio.to_thread(self.journal.drop, old_bot)
                self._tokens.pop(old_bot, None)
                self._reconciled.discard(old_bot)
            try:
                await asyncio.to_thread(self.tokens.delete, role, agent.get("token_item"))
            except TokenStoreError as exc:
                # The binding below writes the same item in place, and a stored
                # token of another bot is never used.
                logger.warning("own chat %s: the old bot's token was not deleted (%s)",
                               role, exc)
            agent["token_item"] = None
            await self.store.save()
            new_rec = self.store.bots.get(new_bot)
            if new_rec is not None:
                new_rec.update(phase=BINDING, role=role)
                agent["bot_id"] = new_bot
            agent["change"] = None
            await self.store.save()
            logger.info("own chat %s: moved to its new bot %s", role, new_bot)

    async def boot(self) -> None:
        """Boot order: the resident's bot first, then every bot's phase
        completed or rolled back — a bound or dormant bot against its role's
        committed declaration first, and an agent endpoint is built, started
        and delivers only once its own reconcile is done. Casa posts no offer
        by itself: the resident makes it."""
        if self.host.operator_id() is None:
            return
        status = await self.host.manager_check()
        if status == "unauthorized":
            self._manager_unauthorized()
        for role in sorted(self._switch_held):
            agent = self.store.agents.get(role) or {}
            change = agent.get("change") or {}
            new = (self.store.bots.get(change.get("new_bot")) or {}).get("username") or ""
            old = change.get("old_username", "")
            await self._edit(
                agent.get("offer_card"),
                f"{self._label(role)} still had something open in "
                f"@{old}, so the move to @{new} waits. "
                f"Ask {self._resident()} again once it's done.")
            await self._remember(role, f"{self._label(role)}'s move from @{old} to @{new} "
                                       f"waits: something is still open in @{old}.")
        self._switch_held.clear()
        for bot_id in sorted(self.store.bots):
            async with self._lock(bot_id):
                try:
                    await self._reconcile_locked(bot_id)
                except Exception:  # noqa: BLE001 — one bot never blocks the others
                    logger.exception("own chat bot %s: boot reconcile failed", bot_id)
                    self._schedule_retry(bot_id, "boot reconcile failed")

    async def reconcile_role(self, role: str) -> None:
        """An install, upgrade, rollback or uninstall committed for *role*:
        its bot follows the committed declaration, and a change whose new bot
        does not exist yet is dropped once the role no longer declares a
        chat."""
        agent = self.store.agents.get(role)
        change = (agent or {}).get("change")
        if change is not None and change["new_bot"] is None and not self.declared(role):
            agent["change"] = None
            await self.store.save()
        found = self.store.bot_of(role)
        if found is None:
            return
        bot_id = found[0]
        async with self._lock(bot_id):
            rec = self.store.bots[bot_id]
            if rec["phase"] == BOUND and not self.declared(role):
                await self._go_dormant(bot_id)
            elif rec["phase"] == DORMANT and self.declared(role):
                rec["phase"] = BINDING
                await self.store.save()
                await self._step_binding(bot_id)
            elif rec["phase"] == BOUND:
                await self._self_setup(bot_id, role)

    async def on_uninstall(self, role: str) -> None:
        """An uninstall committed for *role*: every bot that is still its
        agent's — the bound or dormant one, and a pending change's new bot —
        is retired (:meth:`_step_retiring`), and the change is dropped. An
        upgrade that drops the declaration does not come here: its bot goes
        dormant (:meth:`reconcile_role`)."""
        agent = self.store.agents.get(role)
        if agent is None:
            return
        async with self._registry_lock:
            change = agent.get("change")
            bots = {bot_id for bot_id, rec in self.store.bots.items()
                    if rec.get("role") == role and rec["phase"] in _LIVE}
            if change is not None and change["new_bot"] is not None:
                bots.add(change["new_bot"])
            if change is not None:
                agent["change"] = None
                await self.store.save()
        for bot_id in sorted(bots):
            async with self._lock(bot_id):
                rec = self.store.bots.get(bot_id)
                if rec is None or rec["phase"] not in _LIVE:
                    continue
                rec.update(phase=RETIRING, role=role)
                await self.store.save()
                await self._step_retiring(bot_id)

    async def on_install(self, role: str) -> None:
        await self.reconcile_role(role)

    async def on_upgrade(self, role: str) -> None:
        await self.reconcile_role(role)

    async def on_persona(self, role: str) -> None:
        found = self.store.bot_of(role)
        if found is None:
            return
        async with self._lock(found[0]):
            if self.store.bots[found[0]]["phase"] == BOUND:
                await self._self_setup(found[0], role)

    async def on_queue(self, role: str) -> None:
        found = self.store.bot_of(role)
        if found is None:
            return
        bot_id = found[0]
        async with self._lock(bot_id):
            rec = self.store.bots[bot_id]
            if rec["phase"] == BOUND and bot_id in self._reconciled:
                await self._release_locked(bot_id)

    async def offer(self, role: str, username: str) -> dict:
        """The resident's ``offer_own_chat``, with the handle it chose."""
        if not self.declared(role):
            return {"status": "error", "kind": "not_declared",
                    "message": f"{self._label(role)} does not have a chat of its own"}
        state = self.state(role)
        if state == "open":
            return {"status": "already_open", "link": self.link_for(role)}
        if state == "not_open":
            agent = self.store.agent(role, create=True)
            previous = agent.get("offer_card")
            text, buttons = self._bound_card(role)
            addr = await self._post(text, buttons)
            if addr is None:
                return {"status": "error", "kind": "delivery_failed",
                        "message": "the card could not be posted"}
            agent["offer_card"] = addr.to_json()
            await self.store.save()
            await self._edit(previous, "Replaced by the card below.")
            return {"status": "open_card_posted", "link": self.link_for(role)}
        if self.bot_id_for(role) is not None:
            return {"status": "error", "kind": "being_set_up",
                    "message": f"{self._label(role)}'s chat is being set up"}
        back = self._released_bot(role, username)
        if back is not None:
            return await self._move_back(role, back)
        refusal = await self._handle_refusal(role, username)
        if refusal is not None:
            return refusal
        return await self.post_offer(role, username)

    async def replace(self, role: str, username: str) -> dict:
        """The resident's request for a new bot for *role*, with the handle it
        chose — or, for the handle of a bot *role* was moved away from, that
        bot again. Refused while something still waits on the current bot.
        Once the new bot exists, asking again requests the restart that moves
        the agent to it."""
        label = self._label(role)
        if not self.declared(role):
            return {"status": "error", "kind": "not_declared",
                    "message": f"{label} does not have a chat of its own"}
        agent = self.store.agents.get(role) or {}
        change = agent.get("change")
        if change is not None:
            old_bot, old_username = change["old_bot"], change["old_username"]
        else:
            found = self.store.bot_of(role)
            if found is None:
                return {"status": "error", "kind": "no_bot",
                        "message": f"{label} has no chat of its own to replace yet"}
            old_bot, old_username = found[0], found[1].get("username") or ""
        busy = self._busy(role, old_bot, old_username)
        if busy is not None:
            return busy
        if change is not None and change["new_bot"] is not None:
            return await self._restart_for_switch(role)
        back = self._released_bot(role, username)
        if back is not None:
            return await self._move_back(role, back)
        refusal = await self._handle_refusal(role, username)
        if refusal is not None:
            return refusal
        res = await self.post_offer(role, username, replace=True)
        if res.get("status") != "offered":
            return res
        return {"status": "change_offered", "suggested_username": username,
                "replaces": f"@{old_username}"}

    async def _move_back(self, role: str, bot_id: int) -> dict:
        """Move *role* back to *bot_id*, a bot it was moved away from: no new
        bot, only the restart that applies a pending switch. Its token is
        fetched first; when Telegram does not hand it over nothing changes —
        and a bot Telegram reports deleted is forgotten, so its handle is an
        ordinary one again."""
        rec = self.store.bots[bot_id]
        username = rec.get("username") or ""
        label = self._label(role)
        token, outcome = await self._fetch(bot_id)
        if token is None:
            if outcome == "deleted":
                async with self._registry_lock:
                    if (self.store.bots.get(bot_id) or {}).get("phase") == RELEASED:
                        del self.store.bots[bot_id]
                        await self.store.save()
                return {"status": "error", "kind": "bot_gone",
                        "message": f"@{username} no longer exists on Telegram, so {label} "
                                   "cannot move back to it. A new bot can be offered "
                                   "under that handle if it is free."}
            return {"status": "error", "kind": "bot_unreachable",
                    "message": f"Telegram did not hand Casa @{username} back: it may "
                               "have been deleted, Casa's bot may no longer manage it, "
                               "or Telegram is not reachable right now."}
        async with self._registry_lock:
            # The fetch awaited: a bot created from an earlier offer, or this
            # same move asked twice, may have claimed the change meanwhile.
            agent = self.store.agent(role, create=True)
            change = agent.get("change")
            if change is None or change["new_bot"] is None:
                if change is None:
                    found = self.store.bot_of(role)
                    change = agent["change"] = {
                        "new_bot": None, "old_bot": agent.get("bot_id"),
                        "old_username": (found[1].get("username") or "") if found else ""}
                change["new_bot"] = bot_id
                rec.update(phase=SWITCHING, role=role)
                self._tokens[bot_id] = token
                if username.lower() not in {h.lower() for h in agent["handles"]}:
                    agent["handles"].append(username)
                name = self._chosen_name(agent)
                agent["label"] = label
                self._suggest(agent, name=name, username=username)
                await self.store.save()
        return await self._restart_for_switch(role)

    async def rename(self, role: str, name: str) -> dict:
        """The resident's request to give *role*'s bot the display name
        *name* (the handle stays). It is kept as the agent's chosen name: a
        bound bot takes it now, through its self-setup, and any later bot at
        its own; the cards keep the persona's name."""
        name = (name or "").strip()
        if not self.declared(role):
            return {"status": "error", "kind": "not_declared",
                    "message": f"{self._label(role)} does not have a chat of its own"}
        if not name or len(name) > MAX_NAME:
            return {"status": "error", "kind": "invalid_name",
                    "message": f"a bot's name is 1–{MAX_NAME} characters"}
        agent = self.store.agent(role, create=True)
        username = (agent.get("suggestion") or {}).get("username") or ""
        agent["label"] = self._label(role)
        self._suggest(agent, name=name, username=username)
        await self.store.save()
        found = self.store.bot_of(role)
        if found is None:
            return {"status": "name_saved", "name": name,
                    "message": "the bot takes this name once it is set up"}
        async with self._lock(found[0]):
            if self.store.bots[found[0]]["phase"] != BOUND:
                return {"status": "name_saved", "name": name,
                        "message": "the bot takes this name once it is set up again"}
            if not await self._self_setup(found[0], role):
                return {"status": "error", "kind": "not_applied", "name": name,
                        "message": "Telegram did not take the name now; Casa sets it "
                                   "again at its next restart"}
        return {"status": "renamed", "name": name}

    def _busy(self, role: str, bot_id: "int | None", username: str) -> "dict | None":
        """What still waits on *bot_id*, as a refusal, or ``None``."""
        if bot_id is None:
            return None
        items = list(self.host.open_items(role, bot_id, False) or [])
        if not items:
            return None
        return {"status": "error", "kind": "busy", "open": items,
                "message": f"Something is still open in @{username}: {', '.join(items)}. "
                           "The change can happen once it is done."}

    async def _restart_for_switch(self, role: str) -> dict:
        """Say on the card that *role* is moving, and ask for the restart that
        moves it. A refused request leaves the move for the next restart.
        While something is still open on the old bot no restart is asked
        for: the card says the move waits, and asking again once it is done
        restarts (``replace``)."""
        agent = self.store.agents[role]
        label = self._label(role)
        new = (agent.get("suggestion") or {}).get("username") or ""
        new_rec = self.store.bots.get(agent["change"]["new_bot"]) or {}
        new = new_rec.get("username") or new
        old_username = agent["change"]["old_username"]
        busy = self._busy(role, agent["change"]["old_bot"], old_username)
        if busy is not None:
            await self._edit(agent.get("offer_card"),
                             f"{label} still has something open in @{old_username}, so "
                             f"the move to @{new} waits. Ask {self._resident()} again "
                             "once it's done.")
            return busy
        await self._edit(agent.get("offer_card"),
                         f"{label} is moving to @{new} and says hi there in a moment.")
        if await self._request_restart(role):
            return {"status": "restarting", "new": f"@{new}"}
        await self._edit(agent.get("offer_card"),
                         f"{label} moves to @{new} when Casa next restarts.")
        return {"status": "restart_failed", "new": f"@{new}",
                "message": "Casa could not restart now; the move happens at its next restart"}

    async def _request_restart(self, role: str) -> bool:
        try:
            ok = bool(await self.host.request_restart())
        except Exception:  # noqa: BLE001 — the move waits for the next restart
            logger.warning("own chat %s: the restart request failed", role, exc_info=True)
            return False
        if not ok:
            logger.warning("own chat %s: the restart request was not accepted", role)
        return ok

    async def drop_change(self, role: str) -> dict:
        """The resident's request to keep *role*'s current bot after all.
        Only before the new bot exists."""
        label = self._label(role)
        async with self._registry_lock:
            agent = self.store.agents.get(role) or {}
            change = agent.get("change")
            if change is None:
                return {"status": "nothing_to_drop"}
            if change["new_bot"] is not None:
                return {"status": "error", "kind": "already_created",
                        "message": f"{label}'s new bot already exists; the move "
                                   "happens at the next restart"}
            agent["change"] = None
            await self.store.save()
        await self._edit(agent.get("offer_card"), f"{label} keeps @{change['old_username']}.")
        return {"status": "dropped", "keeps": f"@{change['old_username']}"}

    def disclosure(self, role: str) -> "dict | None":
        found = self.store.bot_of(role)
        if found is None or not found[1].get("username"):
            return None
        return {"bot": f"@{found[1]['username']}", "released": True}


# ---------------------------------------------------------------------------
# The Telegram side
# ---------------------------------------------------------------------------

class TelegramHost:
    """The lifecycle's view of Telegram and of the rest of Casa: the
    resident's bot (Casa's endpoint), the agent endpoints, the cards, the
    installed agents and the bus."""

    # -- Casa -------------------------------------------------------------

    @staticmethod
    def _transport():
        from channels.telegram_transport import telegram_transport
        return telegram_transport()

    def _casa(self):
        transport = self._transport()
        if transport is None:
            raise RuntimeError("Telegram is not configured")
        return transport.casa_endpoint()

    def operator_id(self) -> "int | None":
        transport = self._transport()
        return transport.operator_user_id() if transport is not None else None

    def resident_role(self) -> str:
        try:
            return getattr(self._casa(), "default_agent", "") or "assistant"
        except RuntimeError:
            return "assistant"

    def resident_name(self) -> str:
        import tools
        cfg = (getattr(tools, "_agent_role_map", None) or {}).get(self.resident_role())
        return getattr(getattr(cfg, "character", None), "name", "") or ""

    def configs(self) -> dict:
        import tools
        registry = getattr(tools, "_specialist_registry", None)
        return dict(registry.all_configs()) if registry is not None else {}

    def queue_registered(self, role: str) -> bool:
        import tools
        bus = getattr(tools, "_bus", None)
        return bus is not None and role in getattr(bus, "queues", {})

    async def manager_me(self) -> dict:
        me = await self._casa().bot.get_me()
        return {"first_name": me.first_name or "", "username": me.username or ""}

    async def handle_taken(self, username: str) -> "bool | None":
        """Whether *username*'s public page shows an existing account:
        ``True`` when it carries the page title block, ``False`` when it
        does not, ``None`` when the page could not be read. It proves a
        handle taken; a reserved or recently freed one looks unused."""
        import aiohttp
        try:
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=_HANDLE_PROBE_TIMEOUT_S)) as session:
                async with session.get(HANDLE_PAGE.format(username)) as resp:
                    if resp.status != 200:
                        return None
                    return "tgme_page_title" in await resp.text()
        except Exception:  # noqa: BLE001 — unknown, never a refusal
            logger.info("own chats: the handle page could not be read", exc_info=True)
            return None

    async def request_restart(self) -> bool:
        """Ask the Supervisor to restart Casa."""
        import supervisor_restart
        return supervisor_restart.accepted(await supervisor_restart.request_app_restart())

    def open_items(self, role: str, bot_id: int, durable_only: bool) -> list[str]:
        """What still waits on *bot_id*, as short phrases."""
        import own_voice
        return own_voice.open_on_bot(role, bot_id, durable_only=durable_only)

    async def manager_check(self) -> str:
        try:
            await self._casa().bot.get_me()
        except Exception as exc:  # noqa: BLE001
            return "unauthorized" if is_unauthorized(exc) else "error"
        return "ok"

    async def fetch_token(self, bot_id: int) -> str:
        """The managed bot's token, from ``getManagedBotToken`` on the
        resident's bot.

        The call goes straight to the bot's request object rather than
        through ``Bot.get_managed_bot_token``: the Bot method logs every
        call's return value at DEBUG, and here that value is the token,
        which the log redaction cannot know yet. The request layer below it
        logs the request URL, never the response body. Failures raise the
        same ``TelegramError`` subclasses as the Bot method; the caller
        registers the token for redaction before anything else uses it."""
        from telegram.request import RequestData
        from telegram.request._requestparameter import RequestParameter
        bot = self._casa().bot
        return await bot.request.post(
            url=f"{bot.base_url}/getManagedBotToken",
            request_data=RequestData(
                parameters=[RequestParameter.from_input("user_id", int(bot_id))]))

    async def restrict_access(self, bot_id: int) -> None:
        await self._casa().bot.set_managed_bot_access_settings(
            user_id=bot_id, is_access_restricted=True)

    # -- one agent's bot --------------------------------------------------

    @staticmethod
    def _bot(token: str):
        from telegram import Bot
        return Bot(token)

    async def probe(self, token: str) -> str:
        try:
            async with self._bot(token) as bot:
                await bot.get_me()
        except Exception as exc:  # noqa: BLE001
            return "unauthorized" if is_unauthorized(exc) else "error"
        return "ok"

    async def set_name(self, token: str, name: str) -> None:
        async with self._bot(token) as bot:
            await bot.set_my_name(name)

    async def set_description(self, token: str, text: str) -> None:
        async with self._bot(token) as bot:
            await bot.set_my_description(text)

    async def set_short_description(self, token: str, text: str) -> None:
        async with self._bot(token) as bot:
            await bot.set_my_short_description(text)

    async def set_commands(self, token: str, commands: list) -> None:
        from telegram import BotCommand
        async with self._bot(token) as bot:
            await bot.set_my_commands([BotCommand(c, d) for c, d in commands])

    async def set_photo(self, token: str, photo: bytes) -> None:
        from telegram import InputProfilePhotoStatic
        async with self._bot(token) as bot:
            await bot.set_my_profile_photo(InputProfilePhotoStatic(photo))

    async def remove_photo(self, token: str) -> None:
        async with self._bot(token) as bot:
            await bot.remove_my_profile_photo()

    # -- endpoints --------------------------------------------------------

    def endpoint(self, bot_id: int):
        from channels.tg_address import EndpointUnavailable
        transport = self._transport()
        if transport is None:
            return None
        try:
            return transport.endpoint(bot_id)
        except (EndpointUnavailable, AddressError):
            return None

    def make_endpoint(self, bot_id: int, token: str, role: "str | None"):
        """A new endpoint for an agent's bot, configured like Casa's own."""
        from channels.telegram import TelegramChannel
        casa = self._casa()
        ep = TelegramChannel(
            bot_token=token, chat_id=casa.chat_id, default_agent=role or "",
            bus=casa._bus, webhook_url=casa._webhook_url,
            rate_limiter=casa._rate_limiter, is_casa=False, known_bot_id=bot_id,
            webhook_secret_for=casa._webhook_secret_for)
        for attr in ("_session_registry",):
            setattr(ep, attr, getattr(casa, attr, None))
        return ep

    async def start_endpoint(self, bot_id: int, token: str, role: "str | None") -> None:
        transport = self._transport()
        if transport is None:
            raise RuntimeError("Telegram is not configured")
        ep = self.endpoint(bot_id)
        if ep is not None and ep.bot_token == token:
            transport.set_endpoint_role(ep, role)
            return
        if ep is not None:
            await ep.stop()
            transport.remove_endpoint(ep)
        ep = self.make_endpoint(bot_id, token, role)
        transport.add_agent_endpoint(ep, bot_id, role)
        await ep.start()

    async def stop_endpoint(self, bot_id: int) -> None:
        ep = self.endpoint(bot_id)
        if ep is None:
            return
        await ep.stop()
        self._transport().remove_endpoint(ep)

    async def notify(self, bot_id: int, text: str) -> bool:
        ep = self.endpoint(bot_id)
        return bool(ep is not None and await ep.notify_operator(text))

    async def speak_first(self, bot_id: int) -> None:
        """The agent's greeting in its own chat, from its endpoint."""
        ep = self.endpoint(bot_id)
        if ep is not None:
            await ep.speak_first()

    async def release_update(self, bot_id: int, update: dict) -> str:
        """The endpoint's normal intake of a held update: ``"accepted"`` once
        it is on its agent's queue, ``"no_target"`` otherwise."""
        ep = self.endpoint(bot_id)
        if ep is None:
            return "no_target"
        return await ep.release_update(update)

    # -- the resident's memory --------------------------------------------

    async def remember(self, role: str, text: str) -> None:
        """Capture *text*, Casa's line about *role*'s chat, as an event in the
        resident's memory: speaker ``casa``, origin ``system``, *role* as its
        speaker id, a ``private`` floor."""
        from channel_policy import writes_to_bank
        from memory import capture, eligibility
        rule = eligibility.admit(eligibility.Source.OWN_CHAT_LINE, text=text,
                                 channel_writes=writes_to_bank("telegram"))
        if rule is None:
            return
        # Detached, like Casa's line for a specialist's post: it belongs to no
        # turn's run.
        capture.record_detached(capture.event(
            role=self.resident_role(), channel="telegram", speaker_kind="casa",
            origin_kind="system", text=text, eligibility=rule,
            origin_tier="private", speaker_id=role))

    # -- cards in the resident's chat (Casa's own cards) ------------------

    async def post_card(self, text: str, buttons: list[tuple[str, str]]) -> "TgAddress | None":
        from output_boundary import casa_text
        casa = self._casa()
        operator = self.operator_id()
        if operator is None:
            return None
        mid = await casa.post_dm_keyboard(
            chat_id=operator, request_id=uuid.uuid4().hex, text=casa_text(text),
            options=[label for label, _ in buttons], urls=[url for _, url in buttons])
        return TgAddress(casa.bot_id, operator, mid) if isinstance(mid, int) else None

    async def edit_card(self, addr: TgAddress, text: str,
                        buttons: list[tuple[str, str]]) -> bool:
        ep = self.endpoint(addr.bot_id)
        if ep is None:
            return False
        return await ep.edit_dm_message(
            addr.chat_id, addr.message_id, text,
            buttons=[(label, "noop") for label, _ in buttons] or None,
            urls=[url for _, url in buttons] or None)

    async def post_ask(self, rid: str, text: str, options: list[str],
                       on_answer: "Callable[[int | None], Any]") -> "TgAddress | None":
        from channels.tg_address import scope as tg_scope
        from output_boundary import casa_text
        from verdict_broker import BROKER

        casa = self._casa()
        operator = self.operator_id()
        if operator is None:
            return None
        bot_id = casa.bot_id
        scope = tg_scope("ask", bot_id, operator)
        req, _created = BROKER.register(
            namespace="resident_ask", scope=scope, request_id=rid,
            timeout_s=365 * 86400.0, detached=True, supersede=False,
            meta={"options": list(options), "bot_id": bot_id, "chat_id": operator,
                  "operator_id": operator, "kind": "own_chat_ask", "_scope": scope})

        async def _post():
            return await casa.post_dm_keyboard(
                chat_id=operator, request_id=rid, text=casa_text(text),
                options=list(options))

        def _finish_factory(message_id: int):
            async def _finish(outcome: dict) -> None:
                if outcome.get("outcome") == "answered":
                    await on_answer(outcome.get("option_index"))
                elif outcome.get("reason") != "casa_shutdown":
                    await on_answer(None)
            return _finish

        await BROKER.ensure_posted(req, _post, _finish_factory)
        mid = req.meta.get("message_id")
        return TgAddress(bot_id, operator, mid) if isinstance(mid, int) else None


# ---------------------------------------------------------------------------
# The process's lifecycle
# ---------------------------------------------------------------------------

_CURRENT: "Lifecycle | None" = None


def current() -> Lifecycle:
    """The process's lifecycle, created on first use over ``/data``."""
    global _CURRENT  # noqa: PLW0603
    if _CURRENT is None:
        _CURRENT = Lifecycle()
    return _CURRENT


def install(lifecycle: "Lifecycle | None") -> None:
    """Use *lifecycle* as the process's (``None`` forgets it)."""
    global _CURRENT  # noqa: PLW0603
    _CURRENT = lifecycle


async def close_current() -> None:
    """Graceful stop: cancel the process's pending retries and in-flight
    reconciles, before the endpoints stop, so none wakes to start or edit
    anything during the teardown. Nothing when no lifecycle was used."""
    if _CURRENT is not None:
        await _CURRENT.close()
