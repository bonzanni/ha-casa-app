"""The test-local harness gives the container the environment the real app does.

Why this exists (#275): in the test image, ``test-local/init-overrides/03-export-env.sh``
replaces ``svc-casa/run`` as the place options become environment variables. The two
drifted apart without anyone noticing: the harness never set the CLI settings the real
script fixes for every session (subagent depth, prompt cache time), nor options added
later (the phone line, contacts), so Casa in a test container was given a different
environment from production.

The test runs the harness script itself and checks three things: with every option set,
it writes every name the real run script exports (a difference must be closed or listed
in ``DELIBERATE`` with its reason); for each input, including the tracked fixtures, every
option that holds a value reaches its variable with that value, and the variables the
real script always sets carry its fixed values and fallbacks. It does not check that an
option left empty is exported as an empty variable, as the real script does for a few.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_RUN = (REPO_ROOT / "casa" / "rootfs" / "etc" / "s6-overlay" / "s6-rc.d"
            / "svc-casa" / "run")
HARNESS = REPO_ROOT / "test-local" / "init-overrides" / "03-export-env.sh"

#: Names the real run script exports that the harness deliberately does not write.
DELIBERATE = {
    "BASHIO_LOG_NO_COLORS": "the test image's svc-casa/run starts Python directly, "
                            "with no bashio in between",
    "OP_SERVICE_ACCOUNT_TOKEN": "the test image removes init-secrets-backend, "
                                "so the secrets backend these go through is absent",
    "ONEPASSWORD_DEFAULT_VAULT": "as OP_SERVICE_ACCOUNT_TOKEN",
}

#: Every option set to a value the real script would export.
FULL_OPTIONS = {
    "public_url": "https://casa.example",
    "claude_oauth_token": "token",
    "telegram_bot_token": "123:abc",
    "telegram_chat_id": "42",
    "telegram_bot_api_base": "http://127.0.0.1:8081",
    "telegram_transport": "polling",
    "webhook_secret": "secret",
    "primary_agent_model": "opus",
    "voice_agent_model": "haiku",
    "enable_terminal": True,
    "casa_tz": "Europe/Amsterdam",
    "contacts_default_region": "NL",
    "phone_enabled": True,
    "phone_transfer_number": "+31600000000",
    "phone_line_number": "+31200000000",
    "phone_owner_name": "Owner",
    "live_voices": "nl_nl",
    "live_api_host": "live.example",
    "log_level": "debug",
    "specialist_max_concurrency": 2,
    "specialist_cost_alert_threshold": 5.0,
    "onepassword_service_account_token": "ops_x",
    "onepassword_default_vault": "Casa",
}


def _real_exports() -> dict[str, str | None]:
    """Each name the real run script exports, with its value when it is a fixed
    literal (``export NAME=value``) and ``None`` when it comes from an option."""
    text = REAL_RUN.read_text(encoding="utf-8")
    names: dict[str, str | None] = {}
    for name, value in re.findall(r"^\s*export ([A-Z][A-Z0-9_]*)=(\S*)", text, re.M):
        literal = value if value and not value.startswith(('"', "$")) else None
        names[name] = literal if names.get(name, literal) == literal else None
    # The phone loop exports through "option:NAME" pairs.
    for name in re.findall(r"\b[a-z_]+:([A-Z][A-Z0-9_]*)\b", text):
        names.setdefault(name, None)
    return names


def _run_harness(tmp_path: Path, options: dict) -> dict[str, str]:
    if shutil.which("jq") is None:
        pytest.skip("jq is not installed")
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps(options), encoding="utf-8")
    env_dir = tmp_path / "env"
    subprocess.run(["sh", str(HARNESS)], check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "OPTIONS": str(opts),
                        "S6_ENV": str(env_dir)})
    # An empty file unsets the variable in s6, so it counts as not written. Every
    # other file is compared byte for byte. The image's reader drops one final
    # newline but keeps carriage returns and inner newlines; the script writes every
    # value with no trailing newline, and this holds it to that, which is stricter
    # than what Casa receives.
    return {p.name: p.read_bytes().decode("utf-8")
            for p in env_dir.iterdir() if p.stat().st_size > 0}


def test_the_parse_of_the_real_run_script_finds_its_exports():
    """A floor for the parser: names from each export form are found."""
    real = _real_exports()
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "PRIMARY_AGENT_MODEL",
                 "CLAUDE_CODE_PROMPT_CACHE_TTL", "PHONE_LINE_NUMBER"):
        assert name in real
    assert real["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "1h"


def test_the_harness_writes_every_name_the_real_run_script_exports(tmp_path):
    written = _run_harness(tmp_path, FULL_OPTIONS)
    missing = set(_real_exports()) - set(written) - set(DELIBERATE)
    assert not missing, (
        f"the real run script exports {sorted(missing)} but the harness does not "
        f"write them: add them to {HARNESS.name}, or to DELIBERATE with a reason")


def test_every_deliberate_difference_is_still_exported_by_the_real_run_script():
    stale = set(DELIBERATE) - set(_real_exports())
    assert not stale, f"no longer exported by the real run script: {sorted(stale)}"


def test_the_harness_gives_the_fixed_settings_their_real_values(tmp_path):
    written = _run_harness(tmp_path, FULL_OPTIONS)
    fixed = {n: v for n, v in _real_exports().items()
             if v is not None and n not in DELIBERATE}
    assert fixed, "the real run script fixes no settings: the parse is broken"
    assert {n: written.get(n) for n in fixed} == fixed


#: The option files the e2e harnesses start containers with.
TRACKED_FIXTURES = ("options.json.example", "options.auth.json")

#: Options whose variable is not the option's name in capitals.
RENAMED = {"claude_oauth_token": "CLAUDE_CODE_OAUTH_TOKEN"}
#: Options the harness deliberately leaves out (their variables are in DELIBERATE).
NOT_EXPORTED = {"onepassword_service_account_token", "onepassword_default_vault"}


def _as_env(value) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _expected(options: dict) -> dict[str, str]:
    """What the real run script gives Casa for *options*, by name: every option that
    holds a value, its fixed settings, and its fallbacks for the always-set ones."""
    out = {RENAMED.get(k, k.upper()): _as_env(v) for k, v in options.items()
           if k not in NOT_EXPORTED and v not in ("", None, False)}
    out.update({n: v for n, v in _real_exports().items()
                if v is not None and n not in DELIBERATE and n != "PHONE_ENABLED"})
    out["PRIMARY_AGENT_MODEL"] = options.get("primary_agent_model") or "opus"
    out["VOICE_AGENT_MODEL"] = options.get("voice_agent_model") or "haiku"
    out["ENABLE_TERMINAL"] = _as_env(bool(options.get("enable_terminal")))
    out["TELEGRAM_TRANSPORT"] = options.get("telegram_transport") or "polling"
    out["CASA_VERSION"] = "dev"
    return out


@pytest.mark.parametrize("options", [
    pytest.param({}, id="no-options"),
    pytest.param(FULL_OPTIONS, id="every-option"),
    pytest.param({**FULL_OPTIONS, "enable_terminal": False, "phone_enabled": False,
                  "public_url": ""}, id="switches-off"),
    *(pytest.param(json.loads((REPO_ROOT / "test-local" / f).read_text(encoding="utf-8")),
                   id=f) for f in TRACKED_FIXTURES),
])
def test_each_option_and_fixed_setting_reaches_casa_with_its_value(tmp_path, options):
    written = _run_harness(tmp_path, options)
    expected = _expected(options)
    assert written == expected


def test_the_models_fall_back_as_in_the_real_run_script(tmp_path):
    options = {k: v for k, v in FULL_OPTIONS.items()
               if k not in ("primary_agent_model", "voice_agent_model")}
    written = _run_harness(tmp_path, options)
    assert written["PRIMARY_AGENT_MODEL"] == "opus"
    assert written["VOICE_AGENT_MODEL"] == "haiku"


def test_phone_enabled_false_writes_no_phone_switch(tmp_path):
    written = _run_harness(tmp_path, {**FULL_OPTIONS, "phone_enabled": False})
    assert "PHONE_ENABLED" not in written
