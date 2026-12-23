"""Shared test fixtures and path setup for Casa tests.

Also installs the `telegram.*` package stubs needed by the Telegram
channel tests. Installing here (once, at session start) guarantees
that every test file sees the SAME `NetworkError` / `TimedOut` /
`TelegramError` class objects, so `except NetworkError:` in
`channels.telegram` catches exceptions raised in tests via these
names. If each test file installed its own stubs instead, pytest's
alphabetical discovery order would decide which file's class "wins",
and later files' locally-defined `_FakeNetworkError` would diverge
from the one production code catches.
"""

import sys
import types
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Ensure the Casa package root is importable.
_casa_root = str(Path(__file__).resolve().parent.parent / "casa" / "rootfs" / "opt" / "casa")
if _casa_root not in sys.path:
    sys.path.insert(0, _casa_root)


# ---------------------------------------------------------------------------
# Memory cage, invoker-independent half. The documented systemd-run cage
# (CLAUDE.md) only protects runs that remember to use it; on 2026-07-24 an
# uncaged pytest (different repo, same machine) hit 22 GB anon RSS and took
# down the WSL VM. Cap this process's address space so a runaway test fails
# inside pytest (usually MemoryError; native allocators may abort) instead
# of taking the VM. The full unit gate peaks well under 1 GiB RSS; 12 GiB VA
# is pure backstop. Override with PYTEST_RLIMIT_AS_GB (<=0 or a malformed
# value disables). Keep the external systemd-run cage too — RLIMIT_AS is
# per-process, not per-tree, and only guards from conftest import onward.
import math as _math
import os as _os
import resource as _resource

try:
    _cap_gb = float(_os.environ.get("PYTEST_RLIMIT_AS_GB", "12"))
except ValueError:
    _cap_gb = 0.0
if not _math.isfinite(_cap_gb):
    _cap_gb = 0.0
# The cap is PER PROCESS, so running under xdist multiplies the total
# allowance by the worker count — twelve workers would turn a 12 GiB backstop
# into 144 GiB, in a repo that has twice lost the VM to a runaway pytest.
# Divide it across the workers, with a floor, because this limit is a blunt
# instrument: it bounds ADDRESS SPACE, not resident memory, and CPython
# reserves far more VA than it ever touches. Real aggregate memory is bounded
# by the systemd cage the Makefile now applies automatically; this stays a
# per-process backstop for anyone who bypasses it.
if _cap_gb > 0:
    try:
        _workers = int(_os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
    except ValueError:
        _workers = 1
    if _workers > 1:
        # Floor at 6 GiB: 2 GiB proved too tight (a worker hit MemoryError in
        # the full parallel run — RLIMIT_AS bounds ADDRESS SPACE, and CPython
        # reserves far more VA than it uses). Real aggregate memory is the
        # cage's job, not this one's.
        _cap_gb = max(6.0, _cap_gb / _workers)
if _cap_gb > 0:
    try:
        _cap_bytes = int(_cap_gb * 1024**3)
        _soft, _hard = _resource.getrlimit(_resource.RLIMIT_AS)
        if _cap_bytes > 0 and (_soft == _resource.RLIM_INFINITY
                               or _soft > _cap_bytes):
            _resource.setrlimit(_resource.RLIMIT_AS, (_cap_bytes, _hard))
    except (OverflowError, ValueError, OSError):
        pass  # unrepresentable override — run uncaged rather than not at all


# ---------------------------------------------------------------------------
# telegram.* stubs — shared canonical exception classes across all tests.
# ---------------------------------------------------------------------------


class _FakeTelegramError(Exception):
    pass


class _FakeNetworkError(_FakeTelegramError):
    pass


class _FakeTimedOut(_FakeNetworkError):
    pass


class _FakeBadRequest(_FakeNetworkError):
    # Mirrors real PTB 22.7: BadRequest -> NetworkError -> TelegramError
    # (verified empirically 2026-07-12).
    pass


class _FakeForbidden(_FakeTelegramError):
    # Real PTB 22.7: Forbidden -> TelegramError.
    pass


class _FakeRetryAfter(_FakeTelegramError):
    # Real PTB 22.7: RetryAfter -> TelegramError, carrying a .retry_after attr.
    def __init__(self, retry_after=0, *a, **k):
        super().__init__(f"Flood control exceeded. Retry in {retry_after} seconds")
        self.retry_after = retry_after


class _FakeInvalidToken(_FakeTelegramError):
    # Real PTB 22.7: InvalidToken -> TelegramError (verified 2026-08-14).
    # A SERVER REFUSAL for INV-TG-006's purposes: PTB raises it from a 401/404
    # response, so the call was evaluated and declined.
    def __init__(self, *a, **k):
        super().__init__("Invalid token")


class _FakeChatMigrated(_FakeTelegramError):
    # Real PTB 22.7: ChatMigrated -> TelegramError, carrying .new_chat_id.
    def __init__(self, new_chat_id=0, *a, **k):
        super().__init__(f"Group migrated to supergroup. New chat id: {new_chat_id}")
        self.new_chat_id = new_chat_id


class _FakeConflict(_FakeTelegramError):
    # Real PTB 22.7: Conflict -> TelegramError, built from an HTTP 409 response.
    # A SERVER REFUSAL for INV-TG-006 (Sol + Terra, diff r3).
    pass


class _FakeInputFile:
    """Value-shape stand-in for telegram.InputFile — captures the wrapped bytes
    and filename so send_media tests can assert on them."""

    def __init__(self, obj, filename=None, **kw):
        self.data = obj.getvalue() if hasattr(obj, "getvalue") else obj
        self.filename = filename


class _FakeMessageEntity:
    """Value-shape stand-in for telegram.MessageEntity.

    Carries the type constants the parser uses and a codepoint→UTF-16 offset
    adjustment matching PTB's ``adjust_message_entities_to_utf_16`` for BMP and
    astral characters. Equality is (type, offset, length) so tests can compare.
    """

    BOLD = "bold"
    ITALIC = "italic"
    CODE = "code"
    PRE = "pre"
    TEXT_LINK = "text_link"
    DATE_TIME = "date_time"
    EXPANDABLE_BLOCKQUOTE = "expandable_blockquote"

    def __init__(self, type, offset, length, url=None, unix_time=None,
                 date_time_format=None, **kwargs):
        self.type = type
        self.offset = offset
        self.length = length
        self.url = url
        self.unix_time = unix_time
        self.date_time_format = date_time_format

    def __eq__(self, other):
        return (
            isinstance(other, _FakeMessageEntity)
            and (self.type, self.offset, self.length)
            == (other.type, other.offset, other.length)
        )

    def __repr__(self):
        return f"_FakeMessageEntity({self.type!r}, {self.offset}, {self.length})"

    @staticmethod
    def shift_entities(by, entities):
        shift = by if isinstance(by, int) else len(by.encode("utf-16-le")) // 2
        return [_FakeMessageEntity(e.type, e.offset + shift, e.length, url=e.url,
                                   unix_time=e.unix_time,
                                   date_time_format=e.date_time_format)
                for e in entities]

    @staticmethod
    def adjust_message_entities_to_utf_16(text, entities):
        out = []
        for e in entities:
            off16 = len(text[:e.offset].encode("utf-16-le")) // 2
            len16 = len(text[e.offset:e.offset + e.length].encode("utf-16-le")) // 2
            out.append(_FakeMessageEntity(
                e.type, off16, len16, url=e.url, unix_time=e.unix_time,
                date_time_format=e.date_time_format))
        return out


def _install_telegram_stubs() -> None:
    if "telegram" in sys.modules and getattr(
        sys.modules["telegram"], "_casa_stub", False,
    ):
        return

    tg = types.ModuleType("telegram")
    tg._casa_stub = True  # type: ignore[attr-defined]
    tg.Update = MagicMock()

    tg_const = types.ModuleType("telegram.constants")
    tg_const.ChatAction = MagicMock()
    tg.constants = tg_const

    tg_err = types.ModuleType("telegram.error")
    tg_err.TelegramError = _FakeTelegramError
    tg_err.NetworkError = _FakeNetworkError
    tg_err.TimedOut = _FakeTimedOut
    tg_err.BadRequest = _FakeBadRequest
    tg_err.Forbidden = _FakeForbidden
    tg_err.RetryAfter = _FakeRetryAfter
    tg_err.InvalidToken = _FakeInvalidToken
    tg_err.ChatMigrated = _FakeChatMigrated
    tg_err.Conflict = _FakeConflict
    tg.error = tg_err

    tg.MessageEntity = _FakeMessageEntity
    tg.InputFile = _FakeInputFile

    # R5 (v0.89.0): reaction primitive for the `react` framework tool.
    class _FakeReactionTypeEmoji:
        def __init__(self, emoji):
            self.emoji = emoji

        def __repr__(self):
            return f"_FakeReactionTypeEmoji({self.emoji!r})"

    tg.ReactionTypeEmoji = _FakeReactionTypeEmoji

    # #1434: reply threading — keeps the constructor kwargs for inspection.
    class _FakeReplyParameters:
        def __init__(self, message_id, *, allow_sending_without_reply=None,
                     quote=None, **kw):
            self.message_id = message_id
            self.allow_sending_without_reply = allow_sending_without_reply
            self.quote = quote

        def to_dict(self):
            return {k: v for k, v in vars(self).items() if v is not None}

    tg.ReplyParameters = _FakeReplyParameters

    # A rich message is sent as a raw API call that names its return type.
    class _FakeMessage:
        def __init__(self, message_id=None, **kw):
            self.message_id = message_id

    tg.Message = _FakeMessage

    # Slice 5g: an operator link is posted without a link preview.
    class _FakeLinkPreviewOptions:
        def __init__(self, is_disabled=None, **kw):
            self.is_disabled = is_disabled

        def to_dict(self):
            return {k: v for k, v in vars(self).items() if v is not None}

    tg.LinkPreviewOptions = _FakeLinkPreviewOptions

    # A guest query's answer: the inline result wrapping the message content
    # (kwargs kept for inspection) and what Telegram returns for it.
    class _FakeInputTextMessageContent:
        def __init__(self, message_text, parse_mode=None, entities=None, **kw):
            self.message_text = message_text
            self.parse_mode = parse_mode
            self.entities = entities

    class _FakeInlineQueryResultArticle:
        def __init__(self, id, title, input_message_content, **kw):
            self.id = id
            self.title = title
            self.input_message_content = input_message_content

    class _FakeSentGuestMessage:
        def __init__(self, inline_message_id, **kw):
            self.inline_message_id = inline_message_id

    tg.InputTextMessageContent = _FakeInputTextMessageContent
    tg.InlineQueryResultArticle = _FakeInlineQueryResultArticle
    tg.SentGuestMessage = _FakeSentGuestMessage

    tg_ext = types.ModuleType("telegram.ext")
    tg_ext.Application = MagicMock()
    # ``builder`` must be a REAL attribute of the stub (a plain function, so
    # Mock stores it in the instance ``__dict__``), not an auto-created child.
    # Tests swap it with ``monkeypatch.setattr(Application, "builder", ...)``;
    # since pytest 9.2 monkeypatch reads the old value from ``__dict__``, and
    # for an auto-created child it finds none and UNDOES the patch with
    # ``delattr`` — which a Mock records as "deleted", so every later
    # ``Application.builder`` in the process raises AttributeError. Calls
    # still behave like the auto child did: one shared mock, same chain.
    _default_builder = MagicMock(name="Application.builder")

    def _application_builder(*args, **kwargs):
        return _default_builder(*args, **kwargs)

    tg_ext.Application.builder = _application_builder
    tg_ext.ContextTypes = MagicMock()

    class _FakeDefaults:
        def __init__(self, link_preview_options=None):
            self.link_preview_options = link_preview_options

    tg_ext.Defaults = _FakeDefaults
    tg_ext.MessageHandler = MagicMock()
    tg_ext.TypeHandler = MagicMock()
    tg_ext.filters = MagicMock()
    tg.ext = tg_ext

    # Simple shim classes so `from telegram import BotCommand, BotCommandScopeChat` works
    class _FakeBotCommand:
        def __init__(self, command, description):
            self.command = command
            self.description = description

    class _FakeBotCommandScopeChat:
        def __init__(self, chat_id):
            self.chat_id = chat_id
            self.type = "chat"

    tg.BotCommand = _FakeBotCommand
    tg.BotCommandScopeChat = _FakeBotCommandScopeChat

    # v0.37.0 E-12 (Phase 2): inline-keyboard primitives — minimal value-shape
    # stubs that preserve the constructor kwargs so tests can inspect them.
    class _FakeInlineKeyboardButton:
        def __init__(self, text, *, callback_data=None, url=None, style=None, **kw):
            self.text = text
            self.callback_data = callback_data
            self.url = url
            self.style = style

        def to_dict(self):
            return {k: v for k, v in vars(self).items() if v is not None}

    class _FakeInlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

        def to_dict(self):
            return {"inline_keyboard": [[b.to_dict() for b in row]
                                        for row in self.inline_keyboard]}

    tg.InlineKeyboardButton = _FakeInlineKeyboardButton
    tg.InlineKeyboardMarkup = _FakeInlineKeyboardMarkup

    # python-telegram-bot also surfaces CallbackQueryHandler from telegram.ext;
    # ext stubs are a MagicMock above, so this just lives there too.
    tg_ext.CallbackQueryHandler = MagicMock()

    # INV-TG-009 (#846): the channel subclasses the library's request class so
    # every serialized form value is normalised below every sender. A plain
    # base class (no behaviour) lets that subclass be defined at import time
    # under the stub; its ``do_request`` is never reached in-process — the
    # real one is pinned by tests/test_telegram_surrogate_boundary.py in a
    # subprocess against the real library.
    tg_req = types.ModuleType("telegram.request")

    class _FakeHTTPXRequest:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    tg_req.HTTPXRequest = _FakeHTTPXRequest
    tg.request = tg_req

    sys.modules["telegram"] = tg
    sys.modules["telegram.constants"] = tg_const
    sys.modules["telegram.error"] = tg_err
    sys.modules["telegram.ext"] = tg_ext
    sys.modules["telegram.request"] = tg_req


_install_telegram_stubs()


# ---------------------------------------------------------------------------
# Forum group fakes — used by the telegram channel's tests.
# ---------------------------------------------------------------------------


@dataclass
class _FakeTopicState:
    thread_id: int
    name: str


@dataclass
class _FakeForumSupergroup:
    chat_id: int
    topics: dict = field(default_factory=dict)
    _next_thread_id: int = 1001
    messages_by_thread: dict = field(default_factory=lambda: defaultdict(list))
    bot_can_manage_topics: bool = True


class _FakeTelegramBot:
    def __init__(self):
        self.messages: list = []
        self.reactions: list = []    # (chat_id, message_id) of each reaction set
        self._supergroups: dict = {}

    async def set_message_reaction(self, *, chat_id, message_id, reaction):
        self.reactions.append((chat_id, message_id))
        return True

    def _require_supergroup(self, chat_id):
        if chat_id not in self._supergroups:
            self._supergroups[chat_id] = _FakeForumSupergroup(chat_id=chat_id)
        return self._supergroups[chat_id]

    async def create_forum_topic(self, chat_id, name, **kw):
        sg = self._require_supergroup(chat_id)
        tid = sg._next_thread_id
        sg._next_thread_id += 1
        sg.topics[tid] = _FakeTopicState(thread_id=tid, name=name)
        return MagicMock(message_thread_id=tid)

    async def send_message(self, chat_id, text, message_thread_id=None, **kw):
        # Always register the supergroup so tests can inspect _supergroups[chat_id].
        sg = self._require_supergroup(chat_id)
        if message_thread_id is not None:
            sg.messages_by_thread[message_thread_id].append(text)
        else:
            self.messages.append((chat_id, text))
        return MagicMock(message_id=1)

    async def get_chat_member(self, chat_id, user_id, **kw):
        sg = self._require_supergroup(chat_id)
        m = MagicMock()
        m.can_manage_topics = sg.bot_can_manage_topics
        return m

    async def get_me(self):
        m = MagicMock()
        m.id = 4242
        return m


@pytest.fixture
def fake_telegram_bot():
    return _FakeTelegramBot()


@pytest.fixture(autouse=True)
def _agent_active_singletons_restored():
    """#818, generalised for #911 (defect B): snapshot EVERY ``active_*`` name
    on the ``agent`` module at each test's setup and restore THE SNAPSHOT at its
    teardown — restoring names the test deleted and removing names it added.

    ``agent.py`` declares two of them ("written by ``casa_core.main`` so tool
    handlers can reach them without circular imports": ``active_runtime``,
    ``active_session_registry``); ``casa_core.main`` used to write a sixth,
    ``active_observer``, that ``agent.py`` never declared. Every consumer
    resolves them at CALL time with ``getattr(agent_mod, "<name>", None)``
    and gates each use on ``hasattr`` — a
    predicate a ``MagicMock`` satisfies unconditionally — so a leaked mock does
    not fail loudly: it reaches an ``await`` inside a log-and-continue arm and
    the caller degrades to its fallback text.

    That is #818's defect twice over. #818 covered ``active_runtime``: a leaked
    ``CasaRuntime`` whose ``trigger_registry`` is a ``MagicMock`` made two
    truthiness probes fire in later, unpatched tests. #911 defect B is the same
    shape on ``active_engagement_driver``:
    ``tests/test_delegate_to_agent_interactive.py`` bare-assigns a ``MagicMock``
    at four points and restores none of them, and
    ``tests/test_emit_completion_tool.py``'s partial-marker test then reads the
    finalize funnel's fallback text (measured: those two files in that order,
    ``1 failed, 127 passed in 5.29s``; the reverse order and each file alone are
    green). ``tests/test_requires_contract.py`` leaks the same global and bites
    nobody today only because it sorts after the victim.

    A SWEEP rather than a list of names, deliberately: the seventh name is not
    declared in ``agent.py`` at all, so any enumeration is already incomplete on
    the day it is written, and the eighth would leak silently. ``--dist loadfile``
    hides this class by scheduling accident, not by isolation, so a leak can sit
    green for months and then turn a gate red on a rename.

    Restore-to-snapshot, never force-``None``: a module- or session-scoped
    baseline bound before this function-scoped fixture runs must come back
    exactly (a ``monkeypatch.setattr`` inside a test is fine — it restores
    first, to the same value). Same defect class and the same shape as the
    broker fixture below (#783); pinned by
    ``tests/test_active_runtime_isolation.py`` (#818's own pairs) and
    ``tests/test_active_singleton_isolation.py`` (the family, the deletion arm,
    the introduced-name arm and the degraded lane).

    Test-only: production binds each global once and never rebinds it.

    **The NAME matters: this must sort first among this file's autouse fixtures,
    and `tests/test_agent_singleton_restore_order.py` pins that it does.** Its
    teardown DELETES the ``active_*`` names a test introduced, and
    ``monkeypatch``'s undo of a ``setattr(..., raising=False)`` is an
    unconditional ``delattr`` — whichever of the two runs second raises
    ``AttributeError``. Teardown is the reverse of setup, and pytest builds the
    autouse list from ``dir(conftest)``, which is SORTED
    (`_pytest/fixtures.py:parsefactories`) — so a name sorting before every
    autouse fixture that requests ``monkeypatch`` is set up before the
    ``monkeypatch`` instance exists, and torn down after its undo. Measured:
    named ``_restore_...`` it sorted after ``_fresh_reload_locks(monkeypatch)``
    and all 29 tests of ``tests/test_topic_cleanup_tool.py`` — whose module
    autouse fixture pinned ``active_observer`` to ``None`` with ``raising=False``
    — ERRORed in ``monkeypatch.undo``.

    Guarded like ``_fresh_reload_locks`` above, and for a reason that is not
    hypothetical: ``qa.yml``'s root lane runs
    ``tests/test_private_state_dropped_uid.py`` in a bare ``python:3.11-slim``
    with only pytest installed, where ``agent``'s ``from claude_agent_sdk
    import ...`` has no SDK to find — and this fixture still runs at each of
    that file's tests' setup. Nothing to snapshot there, so nothing to
    restore. Pinned by ``TestRestoreFixtureWithoutAgent`` in each of the two
    files above."""
    try:
        import agent as _agent
    except ImportError:
        yield
        return

    snapshot = {n: v for n, v in vars(_agent).items() if n.startswith("active_")}
    try:
        yield
    finally:
        for name, value in snapshot.items():
            setattr(_agent, name, value)
        # Materialised BEFORE mutating: `vars()` is the module's live `__dict__`,
        # and deleting from it while iterating raises.
        for name in [n for n in vars(_agent) if n.startswith("active_")]:
            if name not in snapshot:
                delattr(_agent, name)


@pytest.fixture(autouse=True)
def _isolate_resident_bindings(tmp_path, monkeypatch):
    """Personality Phase A, Task 8: point the resident instance-tuple root
    (``CASA_BINDINGS_DIR``, consumed by agent_loader's boot-time binding
    reconciliation) at a per-test tmp dir. Without this, any test that loads a
    resident agent would try to write its active/desired binding tuple under the
    real ``/config/bindings`` tree (unwritable in CI, cross-test-polluting
    locally). Production leaves the env var unset and uses ``/config/bindings``.
    Harmless for tests that never load a resident — it only sets an env var."""
    monkeypatch.setenv("CASA_BINDINGS_DIR", str(tmp_path / "casa-bindings"))
    yield


@pytest.fixture(autouse=True)
def _tool_descriptions_state_reset():
    """``casa_core.main()`` binds ``tool_descriptions`` to its loop; a test that runs it
    would leave the next test on that worker a bound, closed loop and a warm cache."""
    yield
    import tool_descriptions
    tool_descriptions._reset_for_tests()


@pytest.fixture(autouse=True)
def _delegation_task_sets_without_closed_loops():
    """#1545: drop every delegation task whose loop is closed before each test.

    ``tools._delegation_settle_tasks`` and ``_delegation_callback_tasks`` lose a
    member through a done callback on the member's own loop. A task still
    pending when its test's loop closed never runs that callback and stays in
    the set, and the next test that gathers the set fails with "attached to a
    different loop". Only already-imported ``tools`` is touched: a test that
    never imported it has nothing in the sets."""
    tools_mod = sys.modules.get("tools")
    if tools_mod is not None:
        for task_set in (tools_mod._delegation_settle_tasks,
                         tools_mod._delegation_callback_tasks):
            for task in list(task_set):
                if task.get_loop().is_closed():
                    task_set.discard(task)
    yield


@pytest.fixture(autouse=True)
def _approval_card_model_unreachable(monkeypatch):
    """A protected tool call's approval card is written by a model call
    (``approval_card._ask``) that would start the real CLI. No test reaches it:
    by default the call fails at once, so every challenge gets the card Casa
    writes itself from the arguments, which is deterministic. A test that wants
    a model-written card replaces ``_ask`` with its own reply. The reply cache
    is cleared at both test boundaries so no test reads another's card.

    Guarded like the fixtures above for the bare root lane, where
    ``approval_card`` (it imports ``telegram``) cannot be imported."""
    try:
        import approval_card
    except ImportError:
        yield
        return

    async def _no_model(system: str, user: str) -> str:
        raise RuntimeError("no model in tests")

    monkeypatch.setattr(approval_card, "_ask", _no_model)
    approval_card.clear_cache()
    yield
    approval_card.clear_cache()


@pytest.fixture(autouse=True)
def _consent_lapses_in_test_tmp(tmp_path):
    """#1748: the record of consent cards that timed out unanswered is a file
    under ``/data``, plus the state a failed write left in the module. Each
    test gets its own file in its tmp dir and a module that holds nothing: no
    test writes under ``/data`` and none reads what another test left. The
    patch is this fixture's own, for the whole test, so a test that undoes its
    ``monkeypatch`` does not put the ``/data`` path back.
    ``consent_lapses`` imports only the standard library and ``atomic_io``,
    so this is safe in the SDK-less root lane."""
    import consent_lapses
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(consent_lapses, "PATH", tmp_path / "consent-lapses.json")
        patch.setattr(consent_lapses, "_unsaved", None)
        yield


@pytest.fixture(autouse=True)
def _delegation_threads_in_test_tmp(tmp_path):
    """#1805: the store of delegations that can be followed up is a file under
    ``/data``, written as a delegated run starts. Each test gets its own store
    on a file in its tmp dir: no test writes under ``/data`` and none finds an
    entry another test left. The patch is this fixture's own, as for the
    consent lapses above. ``delegation_threads`` imports only the standard
    library and ``atomic_io``, so this is safe in the SDK-less root lane."""
    import delegation_threads
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(delegation_threads, "THREADS", delegation_threads.ThreadStore(
            str(tmp_path / "delegation-threads.json")))
        yield


@pytest.fixture(autouse=True)
def _fresh_pad_store(monkeypatch):
    """Give every test a fresh scratchpad store, so one test's pads never leak
    into the next."""
    import scratchpad
    monkeypatch.setattr(scratchpad, "PADS", scratchpad.PadStore())


@pytest.fixture(autouse=True)
def _fresh_operator_notice_lock():
    """Rebind ``casa_core._OPERATOR_NOTICE_LOCK`` per test.

    It is a module-level ``asyncio.Lock()`` created at import (#556), so it
    binds to the FIRST running loop that acquires it. Every pytest-asyncio test
    gets its own loop, so the second file in a worker to use an operator
    notifier raised "is bound to a different event loop" — and worse, a loop
    that died holding it left it locked for the rest of the process. The suite
    stayed green only because ``--dist loadfile`` usually scattered those files
    across workers; run `tests/test_placeholder_rewrite_notice.py` and
    `tests/test_plugin_health_notify.py` in one process on v0.196.0 and it
    fails. Reproduced at 978f812 before this batch — not caused by it.

    Test-only: production has exactly one loop for the process's life, so the
    lock there is bound once and correctly. Nothing about the guarantee it
    provides (at most one operator notice in flight) is relaxed here — each
    test simply gets its own instance of it."""
    try:
        import asyncio as _asyncio

        import casa_core as _cc
    except Exception:  # pragma: no cover — import is universal in tests
        yield
        return
    _cc._OPERATOR_NOTICE_LOCK = _asyncio.Lock()
    yield


@pytest.fixture(autouse=True)
def _fresh_reload_locks(monkeypatch):
    """Give every test its own reload lock cache and reader/writer lock.

    ``reload._LOCKS`` caches one ``asyncio.Lock`` per scope key for the
    process's life and ``reload._GLOBAL_RW`` is created once; both are correct
    in production, where there is one event loop. An ``asyncio.Lock`` binds to
    the loop of its FIRST contended acquire, and pytest-asyncio gives each test
    a fresh loop — so a test that genuinely contends on ``agent:<role>`` leaves
    a lock bound to a dead loop for the next test to trip over ("is bound to a
    different event loop"). Several files already reset both by hand; this
    makes the reset the default. Same defect class as the two fixtures below.

    Test-only: nothing about the lock discipline reload enforces is relaxed —
    each test simply gets its own instances of the same locks."""
    try:
        import reload as _reload
    except Exception:  # pragma: no cover — import is universal in tests
        yield
        return
    monkeypatch.setattr(_reload, "_LOCKS", {})
    monkeypatch.setattr(_reload, "_GLOBAL_RW", None)
    # The remembered incomplete retirements are process state of the same
    # kind (#786): one test's failed teardown must not make the next test's
    # sweep retry a role it never touched.
    monkeypatch.setattr(_reload, "_INCOMPLETE_RETIREMENTS", set())
    yield


def _init_tools_globals() -> "tuple[str, ...]":
    """Every module global ``tools.init_tools`` assigns, read from its own
    ``STORE_GLOBAL`` instructions so a global added there is covered the day it
    is added — the sweep argument of ``_agent_active_singletons_restored``."""
    import dis

    import tools as _tools
    return tuple(sorted({i.argval for i in dis.get_instructions(_tools.init_tools)
                         if i.opname == "STORE_GLOBAL"}))


@pytest.fixture(autouse=True)
def _agent_tools_init_globals_restored():
    """Snapshot the globals ``tools.init_tools`` binds at each test's setup and
    restore THE SNAPSHOT at its teardown — the ``agent.active_*`` defect class
    on the ``tools`` module.

    Many tests call ``init_tools`` directly and restore nothing, so the
    ``_channel_manager`` and the rest they bound stayed on the worker for
    whichever file ``--dist loadfile`` scheduled next, and a file green alone
    failed behind another.

    Restore-to-snapshot, never force-``None``, for the reason the ``agent``
    fixture gives: a module-scoped baseline bound before this function-scoped
    fixture must come back exactly. Test-only: production calls ``init_tools``
    once at boot. Guarded like the fixtures above for the bare root lane, where
    ``tools`` cannot be imported. Pinned by
    ``tests/test_tools_init_globals_isolation.py``.

    **The NAME matters, for the reason ``_agent_active_singletons_restored``
    gives:** it must sort before every autouse fixture that requests
    ``monkeypatch``, so it is set up before that instance exists and torn down
    after its undo. Torn down first, a test that called ``init_tools`` and then
    ``monkeypatch.setattr`` one of these globals had monkeypatch reinstate the
    leaked value after this restore (diff review r1, measured).
    ``tests/test_agent_singleton_restore_order.py``'s pairs pin the ordering
    principle; ``test_tools_init_globals_isolation.py`` pins this fixture's
    place in it."""
    try:
        import tools as _tools
        names = _init_tools_globals()
    except ImportError:
        yield
        return
    missing = object()
    snapshot = {n: getattr(_tools, n, missing) for n in names}
    try:
        yield
    finally:
        for name, value in snapshot.items():
            if value is not missing:
                setattr(_tools, name, value)
            elif hasattr(_tools, name):
                delattr(_tools, name)


# #911: process-global LOGGING state, the same defect class as the two fixtures
# below and the one above. `log_cid.install_logging` adds a `_casa_owned` root
# handler, wraps the LogRecord factory, sets the root level and pins two loggers,
# and it has no uninstall — so any test that reaches it, including transitively
# through `casa_core.main()`, left all four for the next test on its worker. That
# is what made `make test-unit-serial` red while `make test-unit` stayed green:
# not isolation, but the accident that `--dist loadfile` scheduled the polluter
# last. Importing the fixture here is what makes it autouse suite-wide; it lives
# in `tests/logging_state.py` beside the residue guard it must nest outside of,
# so the two restorers are defined and reviewed together. `logging_state` imports
# only the standard library and pytest, so this import is safe in qa.yml's
# SDK-less root lane and needs no ImportError guard — one would silently disable
# containment, which is the opposite of what a fail-closed mechanism wants.
from logging_state import casa_logging_containment  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _system_prompt_files_in_test_tmp(tmp_path_factory, monkeypatch):
    """#1570: SDK exec sites write the system prompt to a file. Keep the
    suite's files under pytest's own temp root, never the shared temp dir.
    ``claude_runtime`` imports only the standard library, so this is safe in
    the SDK-less root lane."""
    import claude_runtime
    monkeypatch.setattr(claude_runtime, "SYSTEM_PROMPT_DIR",
                        tmp_path_factory.getbasetemp() / "system-prompts")


@pytest.fixture(autouse=True)
def _isolate_verdict_broker_and_challenges():
    """#783: clear the two process-global request registries at every test
    boundary, so a request one test registers cannot reach the next one.

    ``verdict_broker.BROKER`` (`verdict_broker.py`) and
    ``authz_grants.CHALLENGES`` (`authz_grants.py`) are module-level singletons
    created at import. A ``PendingRequest`` registered inside a test holds a
    future minted by ``asyncio.get_running_loop().create_future()``, i.e. bound
    to that test's pytest-asyncio loop, and the registries kept it after the
    loop closed. Two things then happened to later tests in the same worker:

    * a sweep — ``cancel_all`` / ``cancel`` / ``cancel_scope`` /
      ``cancel_where`` / ``unregister`` — reached ``_finish``, called
      ``set_result`` on the stale future, and because the future carries a
      done-callback, ``Future.__schedule_callbacks`` reached ``call_soon`` on
      the closed loop: ``RuntimeError: Event loop is closed``. That is #783,
      whose victims were ``test_graceful_shutdown_engagement_launch.py`` and
      ``test_plugin_triggers_reconcile.py`` — neither of which leaked anything;
    * more quietly, a leftover ``CHALLENGES._entries`` row deduplicated a later
      test's registration away (no keyboard posted at all) and a leftover
      ``BROKER._retired`` tombstone reattached a later same-key registration to
      the earlier test's outcome.

    Same defect class as ``_fresh_operator_notice_lock`` above, and the same
    reason the suite stayed green for so long: ``--dist loadfile`` decides which
    files share a worker, so co-residency — not load — is the die roll. It
    reproduces serially and deterministically; see
    ``tests/test_global_broker_isolation.py``, which pins it.

    Test-only. Production has exactly one loop for the process's life, so a
    broker future is always resolved on the loop that created it, and nothing
    here relaxes any guarantee the broker or the coordinator makes.

    Three implementation points, each load-bearing:

    * **The containers are CLEARED IN PLACE; the singletons are never rebound.**
      ``casa_core`` and ``tools`` do ``from authz_grants import CHALLENGES`` at
      module import, so those aliases would keep pointing at the polluted
      original — and ``tools``' alias is on the sweep path that produced the
      second victim. The canonical objects are captured at setup so the
      teardown reset reaches them whatever a test's own ``monkeypatch`` rebound
      in between.
    * **Nothing here resolves a future or cancels a task or a timer.**
      Resolving the leaked future is precisely the operation that detonates,
      and ``Task.cancel()`` can reach ``call_soon`` on the same closed loop.
      Dropping the reference is enough: nothing else holds the entry. (Dead
      pending tasks may then be reported by the GC as "Task was destroyed but
      it is pending!" — a stderr note from a task whose loop is already gone.)
    * **It runs only at the two test boundaries**, never mid-test, so
      ``drain_hooks``'s 3.12+ eager-gather livelock guard never sees
      ``_hook_tasks``/``_setup_tasks`` mutated underneath it.

    Imports and attribute access are deliberately UNGUARDED, unlike the
    ``try/except ImportError`` in the neighbouring fixtures: an isolation guard
    that silently degraded after a rename would restore this defect invisibly,
    which is the one failure mode it exists to prevent.

    ``_hook_tasks``, ``_setup_tasks`` and ``_drivers`` are reference hygiene
    rather than behavioural guards — the owning loop cancels its pending tasks
    before closing, and ``drain_hooks`` sync-discards done ones — but they are
    reset with the rest so no container of this class is left accumulating for
    the life of the worker."""
    import authz_grants as _ag
    import verdict_broker as _vb

    broker = _vb.BROKER
    challenges = _ag.CHALLENGES

    def _reset() -> None:
        broker._live.clear()
        broker._retired.clear()
        broker._hook_tasks.clear()
        broker._setup_tasks.clear()
        challenges._entries.clear()
        challenges._drivers.clear()

    _reset()
    try:
        yield
    finally:
        _reset()


# ---------------------------------------------------------------------------
# event_reconcile published-routing isolation (Task 10, plugin-events).
# ---------------------------------------------------------------------------
# ``event_reconcile`` keeps a process-global published routing map that
# defaults to (and fails back to) ``event_spool.ROUTING_UNAVAILABLE`` — the
# fail-closed sentinel that licenses no destructive worker action (decision
# 26). Left alone across tests, a PRIOR test that reconciled events for real
# would leak its published map into a later, unrelated test — so this resets
# it before every test. Minor-2: it resets to the SENTINEL, the actual
# PRODUCTION default/fail-back value — not an authoritative ``{}``, which
# would make ``event_reconcile.get_routed()`` look authoritatively-routeless
# by default across the WHOLE suite (a global accidental authoritativeness
# that could mask a real "must treat as unavailable" bug anywhere a test
# happens to touch event-worker code without realizing it). A handful of
# health-report tests assert an EXACT issue list/count and would otherwise
# pick up the sentinel's own ``event_routing_unavailable`` row; those opt
# into an authoritative empty map explicitly via the ``event_routing_ok``
# fixture below, naming the need rather than inheriting it silently.
# ``tests/test_event_reconcile.py`` has its OWN autouse fixture that
# (redundantly, for clarity/independence from fixture ordering) also pins
# the sentinel per-test via ``monkeypatch``; the two compose cleanly — a
# conftest-level autouse fixture is instantiated before a same-scope one
# declared in the test module.
#
# The same fixture gives every test its own ``_RECONCILE_LOCK`` (#1681), for
# the reason ``_fresh_reload_locks`` gives above: an ``asyncio.Lock`` binds to
# the loop of its first contended acquire, and pytest-asyncio gives each test
# a fresh loop. A consent card's reconcile runs as a background task that
# publishes its routing before it releases the lock, so a test that reconciles
# right after the card's routing appears can contend with it; two such tests
# in one worker then fail with "is bound to a different event loop".
# Production has one loop, so the lock discipline itself is unchanged.
@pytest.fixture(autouse=True)
def _reset_event_routing(monkeypatch):
    try:
        import asyncio as _asyncio

        import event_reconcile
        import event_spool
    except Exception:  # pragma: no cover — module import is universal in tests
        yield
        return
    monkeypatch.setattr(event_reconcile, "_routed", event_spool.ROUTING_UNAVAILABLE)
    monkeypatch.setattr(event_reconcile, "_RECONCILE_LOCK", _asyncio.Lock())
    yield


@pytest.fixture
def event_routing_ok(monkeypatch):
    """Opt-in fixture (Minor-2) for a test whose health-report assertion is
    an EXACT issue list/count that the sentinel's own
    ``event_routing_unavailable`` row would otherwise pollute — publishes an
    authoritative empty routing map instead of the sentinel
    ``_reset_event_routing`` defaults to."""
    import event_reconcile
    monkeypatch.setattr(event_reconcile, "_routed", {})
    yield


class _OperatorSeam:
    """The REAL operator-notice seam (#930): ``casa_core.operator_notify``
    over a real :class:`channels.ChannelManager` with a real, never-started
    :class:`channels.telegram.TelegramChannel` registered. Only the
    channel's ``send_response`` is a spy, so a raise the workers see is the
    seam's own, never a hand-rolled one."""

    def __init__(self, monkeypatch) -> None:
        import functools
        from unittest.mock import AsyncMock

        import casa_core
        from channels import ChannelManager
        from channels.telegram import TelegramChannel

        self._monkeypatch = monkeypatch
        self.manager = ChannelManager()
        self.channel = TelegramChannel(chat_id="123")
        self.manager.register(self.channel)
        self.send = AsyncMock()
        monkeypatch.setattr(self.channel, "send_response", self.send)
        self.notify = functools.partial(casa_core.operator_notify,
                                        self.manager)
        assert self.manager.get("telegram") is self.channel
        assert self.channel.is_ready is False

    async def start_with_failed_bringup(self) -> None:
        """Run the REAL ``ChannelManager.start_all`` → ``TelegramChannel.start``
        with a first bring-up that fails transiently (telegram.py's
        ``NetworkError`` arm): ``start`` returns normally, the channel stays
        not ready. The supervisor and health probe are inert doubles."""
        import channels.telegram as tg
        from telegram.error import NetworkError

        async def _rebuild() -> None:
            raise NetworkError("initial bring-up refused")

        self._install_bringup_doubles(tg, _rebuild)
        await self.manager.start_all()
        if self.channel._probe_task is not None:
            await self.channel._probe_task
        assert self.channel.is_ready is False

    async def begin_start(self) -> None:
        """Enter the REAL ``ChannelManager.start_all`` and suspend it inside
        the first ``TelegramChannel._rebuild``: start has BEGUN and not
        completed. :meth:`finish_start` lets that bring-up fail transiently
        and waits for ``start_all`` to return."""
        import asyncio

        import channels.telegram as tg
        from telegram.error import NetworkError

        entered = asyncio.Event()
        self._release = asyncio.Event()

        async def _rebuild() -> None:
            entered.set()
            await self._release.wait()
            raise NetworkError("initial bring-up refused")

        self._install_bringup_doubles(tg, _rebuild)
        self._start_task = asyncio.ensure_future(self.manager.start_all())
        await entered.wait()
        assert not self._start_task.done()
        assert self.channel.is_ready is False

    async def finish_start(self) -> None:
        self._release.set()
        await self._start_task
        if self.channel._probe_task is not None:
            await self.channel._probe_task

    def _install_bringup_doubles(self, tg, rebuild) -> None:
        class _Supervisor:
            def __init__(self, *a, **k) -> None:
                self.triggers: list[str] = []

            def start(self) -> None:
                pass

            def trigger(self, reason: str) -> None:
                self.triggers.append(reason)

            async def stop(self) -> None:
                pass

        async def _probe() -> None:
            return None

        self._monkeypatch.setattr(tg, "ReconnectSupervisor", _Supervisor)
        self._monkeypatch.setattr(self.channel, "_rebuild", rebuild)
        self._monkeypatch.setattr(self.channel, "_health_probe_loop", _probe)

    def make_ready(self, send_error: Exception) -> None:
        """A ready channel (an app is published) whose send raises."""
        self._monkeypatch.setattr(self.channel, "_app", object())
        self.send.side_effect = send_error
        assert self.channel.is_ready is True


@pytest.fixture
def operator_seam(monkeypatch):
    """#930: the real ``operator_notify`` before the channels have started."""
    return _OperatorSeam(monkeypatch)


@pytest.fixture(autouse=True)
def _fresh_agent_task_state():
    """Forget, after every test, the module-wide state an agent's tasks keep in
    memory: the per-agent lanes and faults, the notes waiting for an agent's
    conversation, the latest sign-in link per plugin, and the opened task
    deliveries. Each lives for the process in production; in a test worker a
    fault one test leaves behind would refuse another file's delegations."""
    yield
    import agent_lane
    import callback_owner
    import chat_notes
    import task_posts
    agent_lane.reset()
    chat_notes.reset()
    callback_owner.reset()
    task_posts.reset()


@pytest.hookimpl(wrapper=True, optionalhook=True)
def pytest_timeout_set_timer(item, settings):
    """A test that outlives the unit gate's ``--timeout`` fails with the awaits its
    event loop was parked on (see ``pending_awaits``), not only the thread stacks."""
    installed = yield
    from pending_awaits import wrap_timeout_handler
    wrap_timeout_handler(settings)
    return installed


@pytest.fixture
def configurator_origin():
    """Set origin_var so the configurator role guard lets the call through."""
    import agent as agent_mod
    tok = agent_mod.origin_var.set({"role": "configurator"})
    try:
        yield
    finally:
        agent_mod.origin_var.reset(tok)


# ---------------------------------------------------------------------------
# Invariant bindings against pytest's own collection (#1736). Every collected
# item is recorded BEFORE `-k`/`-m`/`--deselect` act, so a full-directory run
# knows every node pytest can select, whatever it then runs.
def _load_invariant_collection():
    import importlib.util

    name = "casa_invariant_collection"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().parent.parent / "scripts" / "invariant_collection.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


_COLLECTED_NODE_IDS: set[str] = set()


def pytest_itemcollected(item):
    key = _load_invariant_collection().node_key(item)
    if key is not None:
        _COLLECTED_NODE_IDS.add(key)


@pytest.fixture
def unselectable_invariant_bindings(request):
    """The `tests/` bindings that select no item this session collected; skips the
    test when the session collected only part of `tests/`."""
    collection = _load_invariant_collection()
    why = collection.partial_collection(request.config, Path(__file__).resolve().parent)
    if why is not None:
        pytest.skip(f"invariant bindings need a whole-directory collection: {why}")
    return collection.unselectable("tests/", _COLLECTED_NODE_IDS)
