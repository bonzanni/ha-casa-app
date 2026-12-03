"""A plugin setting that changes while Casa runs.

The value stands in ``plugin-env.conf`` (the file's reader is replaced, nothing
else) and the real ``plugin_env`` reload applies it to ``os.environ``. A
session's CLI process is started on ``os.environ`` as it is at connect, so a
client double that reads the variable in its ``connect`` holds what the
session's plugin servers would run on.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import plugin_env_conf
import reload as reload_mod
import tools as tools_mod

SETTING = "CASA_TEST_PLUGIN_SETTING"


def applied_at_start(monkeypatch, value: str) -> None:
    """The setting as Casa's start applied it; everything is put back when
    the test ends."""
    monkeypatch.setenv(SETTING, value)
    monkeypatch.setattr(reload_mod, "_PLUGIN_ENV_LAST_KEYS", {SETTING})
    monkeypatch.setattr(tools_mod, "_regenerate_plugin_health", lambda extra: None)
    monkeypatch.setattr(plugin_env_conf, "read_entries", lambda: {SETTING: value})


async def reload_with(monkeypatch, value: str | None) -> list[str]:
    """The file now holds *value* for the setting (``None``: its line is
    gone) and the ``plugin_env`` reload runs; its actions."""
    entries = {} if value is None else {SETTING: value}
    monkeypatch.setattr(plugin_env_conf, "read_entries", lambda: entries)
    return await reload_mod.reload_plugin_env(SimpleNamespace())


def seen_at_connect(client_class):
    """*client_class* with a ``setting`` attribute: the setting's value in
    ``os.environ`` when the client connected."""
    class Recording(client_class):
        setting: str | None = None

        async def connect(self):
            self.setting = os.environ.get(SETTING)
            await super().connect()
    return Recording
