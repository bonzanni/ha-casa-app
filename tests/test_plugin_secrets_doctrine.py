"""Explore before asking: the configurator's plugin doctrine and the
assistant's install-brief rule (design 2026-09-15 §2.D, §2.E).

On the production box (2026-09-15) the configurator ended an install with three required
secrets unwired and no vault search, because its recipe said to "return the
candidate items and let the operator choose", its brief told it to report what
the operator still needs to provide, and the assistant then invited the
secrets into the chat. These rules live in shipped prose, so these tests ARE
their enforcement: each pins a whole sentence, collapsed on whitespace, the
same shape ``test_assistant_prompts.py`` uses for the liveness prohibition.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_DEFAULTS = _ROOT / "casa/rootfs/opt/casa/defaults"
_SECRETS = _DEFAULTS / "configurator/doctrine/recipes/plugin/secrets.md"
_ADD = _DEFAULTS / "configurator/doctrine/recipes/plugin/add.md"
_UPDATE = _DEFAULTS / "configurator/doctrine/recipes/plugin/update.md"
_SPEC_INSTALL = _DEFAULTS / "configurator/doctrine/recipes/specialist/install.md"
_SYSTEM = _DEFAULTS / "agents/assistant/prompts/system.md"
_DOCTRINE = _DEFAULTS / "roles/resident/assistant/doctrine.md"


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _read(path: Path) -> str:
    assert path.is_file(), f"doctrine surface moved: {path}"
    return _collapse_ws(path.read_text(encoding="utf-8"))


# --- the configurator: explore, then wire, then ask ------------------------

_SECRETS_RULES = [
    # the result field is where exploration lands
    "`plugin_add` and `plugin_update` already searched the default vault for you",
    # one match, every var maps to one field → wire
    "exactly one item matches and every unresolved variable maps to exactly one field role, wire it",
    # several / unmappable → ask the operator with what was found
    "ask the operator (end your run with the question), naming what you found",
    # never ask for a value
    "Never ask the operator for a secret value",
    # nothing → report what was searched
    "report that vault",
]


@pytest.mark.parametrize("rule", _SECRETS_RULES)
def test_secrets_recipe_orders_explore_wire_ask(rule):
    assert rule in _read(_SECRETS), rule


def test_secrets_recipe_no_longer_defers_the_choice_to_the_operator_by_default():
    """The sentence that made asking the default is gone."""
    text = _read(_SECRETS)
    assert "let the operator choose by name" not in text
    assert "Return the candidate items and let the operator" not in text


def test_secrets_recipe_names_the_world_state_as_the_vault_source():
    text = _read(_SECRETS)
    assert "named in your world state" in text
    assert "(see `config.yaml`)" not in text


def test_secrets_recipe_says_when_a_running_agent_takes_the_new_values():
    """What the configurator tells a person after a reload: when an agent
    that is already in a conversation runs on the new values, and where to
    see that it does not yet."""
    text = _read(_SECRETS)
    assert ("An agent already in a conversation takes the new values at the next "
            "message it gets, from you or from a colleague, while it has no turn and "
            "no helper running, on the same conversation. Until then it keeps the old "
            "values; `verify_plugin_state` shows `previous_settings_in_use` until it "
            "has changed over.") in text
    assert "inherit env at next spawn" not in text


def test_secrets_recipe_reloads_the_agents_the_result_names():
    """Wiring the secrets of an installed plugin takes three steps in order:
    the plugin_env reload, the reload of each agent its result names, and the
    verification. No commit stands in for the second."""
    text = _read(_SECRETS)
    order = text[text.index("## Canonical order"):]
    steps = [order.index(call) for call in (
        'casa_reload(scope="plugin_env")',
        'casa_reload(scope="agent", role="<role>")',
        "verify_plugin_state(")]
    assert steps == sorted(steps)
    assert ("An agent that was left without the plugin because a required value "
            "was missing does not get it at its next message") in text
    assert "The reload's result names each such agent under `reload_next`." in text
    # an agent Casa could not check is not one that needs nothing
    assert "`reload_unchecked` lists agents Casa could not check" in text
    assert "With neither field in the result, no agent has to be reloaded." in text
    assert "a secrets-only commit is empty and reloads nothing" in text
    assert "then reloads the roles" not in text


def test_add_recipe_makes_wiring_a_required_stage():
    text = _read(_ADD)
    # #1077: the vault-search account is owed for every required variable (the
    # #1020 credential-only scope is gone with the split).
    assert ("An answer that leaves a required variable unwired without saying "
            "which vault was searched, for what, and what was found is a doctrine "
            "violation.") in text
    assert "secret_candidates" in text


# --- the assistant: the brief never makes secrets the operator's job ------

_BRIEF_RULE = ("never make an unwired secret the operator's job")
_RELAY_RULE = ("never state a fact the completion did not state")
_NO_SECRETS_IN_CHAT = ("never ask for a secret value in chat")


def test_system_prompt_carries_the_install_brief_rule():
    text = _read(_SYSTEM)
    assert _BRIEF_RULE in text
    assert _NO_SECRETS_IN_CHAT in text


def test_system_prompt_carries_the_relay_adds_nothing_rule():
    assert _RELAY_RULE in _read(_SYSTEM)


def test_rules_reach_a_persona_bound_assistant():
    """A persona-bound resident never reads system.md (INV-PERS-001); the
    compiled role doctrine replaces it. Asserted on the COMPILED text."""
    from markdown_sections import select_markdown_sections

    doctrine = _DOCTRINE.read_text(encoding="utf-8")
    for sentence in (_BRIEF_RULE, _RELAY_RULE, _NO_SECRETS_IN_CHAT):
        assert sentence in _collapse_ws(doctrine), sentence
        for surface in ("Text projection", "Voice projection",
                        "Restricted webhook projection"):
            selected = select_markdown_sections(
                doctrine, ("Core doctrine", surface),
                exclude=("Text projection", "Voice projection",
                         "Restricted webhook projection"))
            assert sentence in _collapse_ws(selected), (sentence, surface)


# --- the other two recipes that wire secrets say the same (diff r1, D6) -----

def test_update_recipe_makes_wiring_a_required_stage():
    text = _read(_UPDATE)
    assert "wiring them is a REQUIRED stage of this update, not a follow-up" in text
    assert "secret_candidates" in text


def test_specialist_install_asks_for_names_never_values():
    text = _read(_SPEC_INSTALL)
    assert "never for a secret value" in text
    assert "the default vault is named in your world state" in text
    assert "a vault name is the installer's choice" not in text


def test_specialist_install_agrees_plugin_settings_before_the_card():
    """#1605: a bundled plugin's `env_names` are agreed at step 2, before the
    approval card (1Password first), and step 7 wires what was agreed."""
    text = _read(_SPEC_INSTALL)
    assert ("**The bundled plugins' settings the inspection's `next` hint names are agreed "
            "here too, before the card**, even when `required_config_names` and "
            "`required_secret_names` are empty: never tell him nothing is needed while the "
            "hint names some.") in text
    assert "It leaves out a name that already holds a value in `plugin-env.conf`" in text
    assert ("For each one it names, search 1Password first (`list_vault_items`, `get_item_fields`), "
            "as `recipes/plugin/secrets.md` says, and ask him only about what nothing found "
            "settles") in text
    assert "for a secret, never its value" in text
    assert "wire what step 2 agreed" in text
    assert text.index("are agreed here too, before the card") < text.index(
        "specialist_install_request_approval(slug=")
    assert "ask the operator to supply THOSE by name once inspection returns" not in text


def test_specialist_upgrade_wires_the_plugin_settings_it_agreed():
    """#1605 (review): an upgrade agrees the hint's plugin settings through
    install steps 2-3, so it must also wire them after `specialist_upgrade`,
    before its commit, or a newly added plugin stays withheld."""
    text = _read(_DEFAULTS / "configurator/doctrine/recipes/specialist/upgrade.md")
    assert ("The result's `verify` holds one `verify_plugin_state` result per owned plugin, "
            "keyed by its `<slug>.<plugin>` name") in text
    rule = ("For each owned plugin with an unresolved secret, wire what step 2 agreed exactly "
            "as `recipes/specialist/install.md` step 7 does: "
            "`set_plugin_env_reference` once per variable, then "
            "`casa_reload(scope=\"plugin_env\")`, then "
            "`verify_plugin_state(plugin_name=\"<slug>.<plugin>\")`.")
    assert rule in text
    assert text.index(rule) < text.index("Then `config_git_commit` (it records the upgrade")
    assert "no separate plugin step here" not in text


def test_configurator_asks_by_ending_its_run():
    """#1605: the configurator tried a question tool it does not have, then
    opened its reply with talk about how it was asking."""
    text = _read(_DEFAULTS / "roles/executor/configurator/doctrine.md")
    assert ("You ask the operator something by ending your run with the question; you have "
            "no question tool.") in text
    assert "with nothing about how you are asking it" in text


def test_secrets_recipe_distinguishes_unreadable_from_nothing_matched():
    text = _read(_SECRETS)
    assert "that is NOT \"nothing matched\"" in text
    assert "report that vault as unreadable" in text


def test_recipes_call_verify_plugin_state_by_its_real_keyword():
    """diff r2 E3: the tool's schema names `plugin_name`; a recipe example
    with `name` is a call the validator refuses."""
    for path in (_ADD, _UPDATE):
        text = _read(path)
        assert "verify_plugin_state(name)" not in text, path.name
        assert "verify_plugin_state(plugin_name=name)" in text, path.name


# --- #1019 / #1020 / #1021 ------------------------------------------------------

def test_secrets_recipe_names_matched_query_and_asks_by_what_the_operator_recognises():
    """#1019: the result field is `matched_query`, never described as a name,
    and a several-matches question describes items by category and field
    roles — never by the search word, never as items sharing a name."""
    text = _read(_SECRETS)
    assert "each named by the query term it matched" not in text
    assert "# name = the term matched" not in text
    assert "{ matched_query, id, category }" in text
    assert "never its title and not its name" in text
    assert ("Describe each item by its category and the roles of its fields — "
            "what the operator can recognise — and never by its `matched_query`") in text
    assert "never two items with the same name" in text
    assert "ids abc123 and def456 — which one?" not in text


def test_a_setup_provided_value_is_the_configurators_to_wire():
    """#1021: nothing wires a casa.setupProvides value on its own; the setup
    tool reports it and the configurator wires it."""
    text = _read(_SECRETS)
    assert "## A value the plugin's setup tool reports (`casa.setupProvides`)" in text
    assert "Nothing wires it on its own" in text
    assert "wiring it is your job" in text
    assert "never report it as something no configurator can do" in text
    install = _read(_SPEC_INSTALL)
    assert "is filled in by the plugin's setup episode" not in install
    assert "A setup-provisioned name is NOT filled in by itself" in install
    assert "wiring it is a configurator's job then" in install
    # diff r1 (Astra S1): the Common-mistakes exclusion no longer covers a
    # setup-provided name once its setup run has reported it.
    assert "they are not the installer's to wire." not in install
    assert "once the plugin's setup run reports its value, wiring it IS a configurator's job" in install


_USER_DOCS = _ROOT / "casa/DOCS.md"


def test_the_user_docs_describe_the_secret_wiring_rule():
    """#1020 (diff round 4, Terra S1): the shipped user documentation is the
    fourth surface that described every required variable as a 1Password
    reference the operator is asked for. #1077 replaced its credential/plain-
    setting split with the single exception (pinned above)."""
    text = _read(_USER_DOCS)
    assert "asks for a 1Password reference (`op://…`) for each" not in text
    assert "A vault name is never mapped to a vault item." in text
    assert "never about an item that merely matched by title" in text
    assert "the setup run reports what to wire and the configurator wires it" in text


_SETUP_REPORT_RULE = ("When a setup tool's result names values for the configurator to "
                      "wire, delegate that report to the configurator and relay what it "
                      "did; the setup run does not wire them itself.")


def test_the_assistant_hands_a_setup_report_to_the_configurator_on_every_surface():
    """#1021: the resident rule, in the unbound prompt and in the compiled role
    doctrine a persona-bound assistant reads (INV-PERS-001), on every
    projection."""
    from markdown_sections import select_markdown_sections

    assert _SETUP_REPORT_RULE in _read(_SYSTEM)
    doctrine = _DOCTRINE.read_text(encoding="utf-8")
    for surface in ("Text projection", "Voice projection",
                    "Restricted webhook projection"):
        selected = select_markdown_sections(
            doctrine, ("Core doctrine", surface),
            exclude=("Text projection", "Voice projection",
                     "Restricted webhook projection"))
        assert _SETUP_REPORT_RULE in _collapse_ws(selected), surface


def test_secrets_recipe_never_speaks_of_labels():
    """diff r4 G3 / r5 H2: the cut returns ids and roles; a recipe sentence or
    example that routes the configurator through labels or titles reintroduces
    the echo. Every example op:// path is id-shaped."""
    text = _read(_SECRETS)
    assert "field label" not in text
    assert "a label works" not in text
    assert "id-or-title" not in text
    assert "op://Casa/" not in text
    assert "op://<vault>/<item id>/<field id>" in text


# --- #1077: one 1Password exception replaces the credential/plain-setting split ---
#
# The operator ruled (#1077) that the v0.320.0 split (#1020) generalised past its
# incident: every unresolved required variable is searched for, except one that
# configures how 1Password itself is used (which vault). Every surface that carried
# the split changes together, so each old sentence is pinned absent by its exact
# text and the replacement is pinned present, sentence by sentence.

_CORPUS_EXPLORATION = _ROOT / "docs/architecture/plugin-secret-exploration.md"

_SPLIT_SURFACES = {
    "secrets": _SECRETS,
    "add": _ADD,
    "specialist-install": _SPEC_INSTALL,
    "user-docs": _USER_DOCS,
    "corpus": _CORPUS_EXPLORATION,
}

_OLD_SPLIT_SENTENCES = [
    ("secrets", "The vault is searched only for a variable that holds a credential — a key, "
     "a token, a client id or secret, a password, an account email."),
    ("secrets", "A required variable the plugin documents as a plain setting — a vault name, "
     "a host, a region, an environment — is never mapped to a vault item: set it from the "
     "plugin's documentation with a literal `op_ref_or_value`, or ask the operator for it "
     "by what it means."),
    ("secrets", "When you cannot tell which it is, read the plugin's README or reference docs "
     "for that variable before searching; when they do not say, treat the variable as a "
     "credential and search for it."),
    ("add", "A completion that leaves a required credential unwired without saying which "
     "vault was searched, for what, and what was found is a doctrine violation; a required "
     "plain setting is set from the plugin's documentation, or asked of the operator by "
     "what it means, and never searched for."),
    ("specialist-install", "For each bundled plugin the inspection listed with a non-empty "
     "`env_names` (mirrored as `required_env_vars` in the commit result, keyed by the SCOPED "
     "registry name `<slug>.<plugin>` — use that exact key as the plugin identifier below), "
     "run the `recipes/plugin/secrets.md` flow now — explore, then wire, then ask — and "
     "search only for a credential; a variable the plugin documents as a plain setting (a "
     "vault name, a host) is set from its documentation, never mapped to an item, and when "
     "its documentation gives no value, ask the operator for it by what it means."),
    ("user-docs", "A **credential** is searched for in your default vault and wired as a "
     "1Password reference (`op://…`); you are asked only which item or field it is when "
     "the search cannot settle it, never for the value itself."),
    ("user-docs", "A **plain setting** — a vault name, a host, a region — is taken from the "
     "plugin's documentation, or you are asked for it by what it means, and is never "
     "mapped to a vault item."),
    ("corpus", "**What the recipe does with the result** (`recipes/plugin/secrets.md`): the "
     "vault is searched only for a variable that holds a credential — a variable the "
     "plugin documents as a plain setting, a vault name or a host, is set from the "
     "plugin's documentation or asked by what it means, never mapped to an item."),
]


@pytest.mark.parametrize("surface,sentence", _OLD_SPLIT_SENTENCES,
                         ids=[f"{s}-{i}" for i, (s, _) in enumerate(_OLD_SPLIT_SENTENCES)])
def test_old_plugin_variable_split_is_absent(surface, sentence):
    assert sentence not in _read(_SPLIT_SURFACES[surface]), sentence


_SINGLE_EXCEPTION = ("Search 1Password for every unresolved required variable not declared "
                     "in `casa.setupProvides`, except a variable that configures how "
                     "1Password itself is used (which vault).")


@pytest.mark.parametrize("surface", sorted(_SPLIT_SURFACES))
def test_each_surface_states_the_single_exception(surface):
    assert _SINGLE_EXCEPTION in _read(_SPLIT_SURFACES[surface]), surface


_CANDIDATE_FIELD = ("A candidate field for a variable is a field whose role matches it, or, "
                    "when no found field's role matches it, a field with no role (null or "
                    "`other_known`) on an item that could hold it.")
_NO_FIELDLESS_ITEM_QUESTION = ("An item holding no candidate field for a variable is never "
                               "put to the operator, even when its title matches.")
_NON_SECRET_FALLBACK = ("If nothing found holds a variable, use the plugin's documentation or "
                        "ask the operator for its value only for a non-secret variable; "
                        "report a secret unwired.")
_CANNOT_TELL_DEFAULT = ("If nothing found holds a variable and you cannot tell whether it is "
                        "a secret, treat it as a secret, never ask the operator for its "
                        "value, and report it unwired.")

_SECRETS_DECISION = [
    ("`ONEPASSWORD_DEFAULT_VAULT` and `OP_SERVICE_ACCOUNT_TOKEN` come from app options, never "
     "from a vault item; the exception also covers a plugin's own vault-name variable."),
    ("A variable whose name or documentation mentions a vault or 1Password counts as "
     "configuring 1Password unless the plugin's documentation says otherwise."),
    ("When it is unclear whether a variable configures 1Password, never map it and ignore "
     "its candidate rows."),
    _CANDIDATE_FIELD,
    _NO_FIELDLESS_ITEM_QUESTION,
    ("Evaluate each variable separately: when an item holds a clear field-role match for "
     "one variable, wire it even when another variable has no candidate field."),
    _CANNOT_TELL_DEFAULT,
    _NON_SECRET_FALLBACK,
    ("A documented default does not bypass searching for a variable outside the "
     "1Password-configuration exception."),
    ("An operator-supplied 1Password reference may skip discovery only for a variable that "
     "does not configure 1Password."),
]


@pytest.mark.parametrize("sentence", _SECRETS_DECISION)
def test_secrets_recipe_pins_the_variable_decision(sentence):
    assert sentence in _read(_SECRETS), sentence


def test_the_cannot_tell_default_is_reworded_not_carried_over():
    assert "treat the variable as a credential" not in _CANNOT_TELL_DEFAULT
    assert "treat the variable as a credential" not in _read(_SECRETS)


def test_missing_field_does_not_force_an_item_question():
    assert "or a variable has no field with a matching role" not in _read(_SECRETS)


@pytest.mark.parametrize("sentence", [_CANDIDATE_FIELD, _NO_FIELDLESS_ITEM_QUESTION])
def test_corpus_defines_candidate_fields(sentence):
    assert sentence in _read(_CORPUS_EXPLORATION), sentence


@pytest.mark.parametrize("surface", ["user-docs"])
def test_human_surfaces_qualify_value_requests(surface):
    assert _NON_SECRET_FALLBACK in _read(_SPLIT_SURFACES[surface]), surface


# --- #1077 regression: no configurator recipe offers an unqualified value ask ---

_RECIPE_SURFACES = [_SECRETS, _ADD, _UPDATE, _SPEC_INSTALL]


@pytest.mark.parametrize("path", _RECIPE_SURFACES, ids=lambda p: p.name)
def test_no_recipe_sentence_asks_for_a_value_without_the_secret_qualifier(path):
    """The ruling's fallback asks for a value; only a non-secret one may be
    asked for. Any recipe sentence that asks and names a value must say
    "non-secret" or be a prohibition — whatever verb form the ask takes."""
    sentences = re.split(r"(?<=[.!?])\s+", _read(path))
    violations = [
        sentence for sentence in sentences
        if re.search(r"\bask\w*\b", sentence, re.I)
        and re.search(r"\bvalues?\b", sentence, re.I)
        and not re.search(r"non-secret|\bnever\b|\bnot\b", sentence, re.I)
    ]
    assert len(violations) == 0, violations
