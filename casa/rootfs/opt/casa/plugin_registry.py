"""Unified plugin architecture — registry + resolver (spec §3.1-§3.3).

The registry file /config/plugins/registry.json is the SINGLE plugin-
assignment authority for every agent tier. Entries pin an immutable
content-addressed artifact in /config/plugins/store/<name>/<artifact-id>/.

Failure scoping: unparseable JSON / unsupported schema_version = registry-
wide invalid; a malformed individual entry = per-entry skip with a recorded
issue. One bad entry never defeats per-plugin degradation.

STDLIB-ONLY imports at module level (the Dockerfile build helper imports
this before the venv exists); atomic_io / plugin_store are imported lazily.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

REGISTRY_PATH = Path("/config/plugins/registry.json")
DEFAULT_REGISTRY_PATH = Path("/opt/casa/defaults/plugin-registry.json")
STORE_ROOT = Path("/config/plugins/store")

SCHEMA_VERSION = 1

TARGET_RE = re.compile(r"^(resident|specialist|executor):[a-z0-9][a-z0-9_-]*$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# S8 plugin access profiles: the name of a manifest-declared tool subset
# (``casa.profiles``) an assignment may hold. ``full`` is reserved for "no
# profile" and is never stored — an absent key IS full access.
PROFILE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")
FULL_PROFILE = "full"
REVISION_RE = re.compile(r"^git:[0-9a-f]{40}$")
BUNDLED_SOURCE = "bundled"
_SOURCE_TYPES = {"github", BUNDLED_SOURCE}
# #923: the reason code for a stored worker target Casa does not serve.
IGNORED_EXECUTOR_TARGET = "operator_executor_target_ignored"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# spec §2: an OWNED entry (one belonging to a specialist plugin bundle, not an
# operator-installed one) carries a scoped `<slug>.<manifest_name>` name and an
# `owner: specialist:<slug>` field. Bounds match the Task 2 slug grammar
# (32 bytes) for the owner slug component; the manifest_name component keeps
# the pre-existing 40-byte NAME_RE-shaped bound.
OWNED_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\.[a-z0-9][a-z0-9-]{0,39}$")
OWNER_RE = re.compile(r"^specialist:[a-z0-9][a-z0-9-]{0,31}$")


def scoped_name(slug: str, manifest_name: str) -> str:
    return f"{slug}.{manifest_name}"


def entry_owner(entry: dict) -> str | None:
    """The entry's validated `owner`, or None if absent/malformed."""
    o = entry.get("owner")
    return o if isinstance(o, str) and OWNER_RE.match(o) else None


def owned_entries_for(slug: str, data: "RegistryData") -> list[dict]:
    """Every entry in `data` owned by specialist `slug`."""
    return [e for e in data.entries if entry_owner(e) == f"specialist:{slug}"]


def normalize_repo(repo: str) -> str:
    return repo.strip().lower()


def normalize_subdir(subdir: str) -> str:
    """Canonical POSIX-relative form (spec 3.2). Collapses repeated
    separators, strips edge slashes; REJECTS backslashes and any '.'/'..'
    segment (identity must never be traversal-ambiguous)."""
    s = subdir.strip()
    if "\\" in s:
        raise ValueError(f"backslash in subdir: {subdir!r}")
    parts = [seg for seg in s.split("/") if seg != ""]
    if any(seg in (".", "..") for seg in parts):
        raise ValueError(f"non-canonical subdir: {subdir!r}")
    return "/".join(parts)


def compute_artifact_id(*, repo: str, revision: str, subdir: str,
                        name: str) -> str:
    ident = "\n".join(
        [normalize_repo(repo), revision, normalize_subdir(subdir), name],
    ).encode("utf-8")
    return hashlib.sha256(ident).hexdigest()


@dataclass(frozen=True)
class PluginIssue:
    name: str
    target: str | None
    stage: str
    reason_code: str
    artifact_id: str | None = None
    # Sol R2-2: for registry-stage issues, the RAW entry's OWN parseable
    # targets, captured at validation time — issue attribution is by entry,
    # never reconstructed by name (a same-named valid entry must not lend
    # its targets to an unscopable invalid one). Not part of the health
    # fingerprint (spec 3.10 uses the first five fields only).
    scoped_targets: tuple[str, ...] = ()
    # #533: free-form, BOUNDED elaboration of reason_code for the health
    # report and operator DM (e.g. the unresolved env var NAMES — never a
    # value). Not part of the fingerprint either, so a detail change never
    # re-alerts.
    detail: "str | None" = None


@dataclass
class RegistryData:
    raw: dict
    entries: list[dict] = field(default_factory=list)
    entry_issues: list[PluginIssue] = field(default_factory=list)
    valid: bool = True


def is_bundled(entry: object) -> bool:
    """#923: is this entry part of the set Casa SHIPS?

    The population discriminator is stated NEGATIVELY on purpose — anything
    that is not the seeded-default source type is an operator plugin — so a
    third source type minted later is refused by default rather than admitted
    by an incomplete allow-list. It is deliberately NOT "name in
    seeded_defaults": that ledger is the permanent no-resurrection record, and
    a default the operator removed and re-added through ``plugin_add`` is
    github-sourced and is theirs, not Casa's.
    """
    if not isinstance(entry, dict):
        return False
    src = entry.get("source")
    return isinstance(src, dict) and src.get("type") == BUNDLED_SOURCE


def ignored_executor_targets(entry: object) -> tuple[str, ...]:
    """#923: this entry's stored ``executor:*`` targets that Casa does not
    serve — empty for a bundled entry, and deduplicated (a hand-edited file
    can repeat a target, and one restriction is one row).

    The operator's decision on #923 (2026-09-10) is that operators cannot
    target executors ("workers") with plugins for now, and that workers come
    with the bundled set Casa ships. The target GRAMMAR is unchanged:
    ``resolve_for("executor:<type>")`` is how the bundled set reaches a worker.
    """
    if is_bundled(entry):
        return ()
    return tuple(t for t in dict.fromkeys(_own_targets(entry))
                 if t.startswith("executor:"))


def effective_targets(entry: object) -> list[str]:
    """The targets Casa actually serves for *entry* (#923) — its stored targets
    minus any worker target an operator plugin is not allowed to hold. This is
    the reporting helper for the RAW surfaces; the runtime authority is the
    projection `_validate_doc` puts into `RegistryData.entries`."""
    if not isinstance(entry, dict):
        return []
    ignored = set(ignored_executor_targets(entry))
    return [t for t in entry.get("targets") or [] if t not in ignored]


def ignored_targets_for(data: "RegistryData", name: str) -> list[str]:
    """The ignored worker targets recorded for *name* at validation time.

    Derived from the issues the validator already emitted rather than kept in
    a second field: one place decides, one place records.
    """
    return [i.target for i in data.entry_issues
            if i.name == name and i.target is not None
            and i.reason_code == IGNORED_EXECUTOR_TARGET]


def _entry_error(entry: object) -> str | None:
    """Return a reason string if the entry is malformed, else None."""
    if not isinstance(entry, dict):
        return "not_a_mapping"
    name = entry.get("name")
    owner = entry.get("owner")
    if owner is None:
        if not isinstance(name, str) or not NAME_RE.match(name):
            return "bad_name"
    else:
        # Owned invariant (spec §2, ONE check): owner shape, scoped name,
        # prefix==owner slug, exclusive specialist target, manifest_name
        # present and == suffix.
        if not isinstance(name, str) or not OWNED_NAME_RE.match(name):
            return "owned_invariant"
        # Whole-branch H: OWNED_NAME_RE structurally admits 32+1+40 = 73 bytes,
        # one past the 72-byte scoped-name invariant (specialist_component's
        # MAX_SCOPED_NAME_BYTES). Enforce the byte bound here too — the
        # registry-load invariant must reject a 73-byte owned name that the
        # regex alone would wave through.
        if len(name.encode()) > 72:
            return "owned_invariant"
        if not isinstance(owner, str) or not OWNER_RE.match(owner):
            return "owned_invariant"
        slug_part, _, mname_part = name.partition(".")
        if owner != f"specialist:{slug_part}":
            return "owned_invariant"
        if entry.get("manifest_name") != mname_part:
            return "owned_invariant"
        if entry.get("targets") != [owner]:
            return "owned_invariant"
        # S8: a bundle's own plugins are full by construction — an owned
        # entry never carries a profile.
        if "profiles" in entry:
            return "owned_invariant"
    src = entry.get("source")
    if not isinstance(src, dict):
        return "bad_source"
    if src.get("type") not in _SOURCE_TYPES:
        return "bad_source_type"
    repo = src.get("repo")
    if not isinstance(repo, str) or not _REPO_RE.match(repo):
        return "bad_repo"
    if not isinstance(src.get("ref"), str) or not src["ref"]:
        return "bad_ref"
    revision = src.get("revision")
    if not isinstance(revision, str) or not REVISION_RE.match(revision):
        return "bad_revision"
    subdir = src.get("subdir", "")
    if not isinstance(subdir, str):
        return "bad_subdir"
    try:
        normalize_subdir(subdir)
    except ValueError:
        return "bad_subdir"
    if not isinstance(entry.get("version"), str) or not entry["version"]:
        return "bad_version"
    targets = entry.get("targets")
    if not isinstance(targets, list) or not all(
        isinstance(t, str) and TARGET_RE.match(t) for t in targets
    ):
        return "bad_targets"
    # S8: the OPTIONAL sibling ``profiles`` map — keys ⊆ targets, values are
    # profile NAMES (never ``full``). Same posture as ``bad_targets``: the
    # entry is invalid, the registry is not. ``targets`` itself is untouched,
    # so every consent identity computed over sorted targets is unchanged.
    if "profiles" in entry:
        profiles = entry.get("profiles")
        if not isinstance(profiles, dict):
            return "bad_profiles"
        for k, v in profiles.items():
            if not isinstance(k, str) or k not in targets:
                return "bad_profiles"
            if (not isinstance(v, str) or v == FULL_PROFILE
                    or not PROFILE_NAME_RE.fullmatch(v)):
                return "bad_profiles"
    expected = compute_artifact_id(
        repo=repo, revision=revision, subdir=subdir, name=name,
    )
    if entry.get("artifact_id") != expected:
        return "artifact_id_mismatch"
    return None


def _own_targets(raw_entry: object) -> tuple[str, ...]:
    """Parseable targets of THIS raw entry only (Sol R2-2)."""
    if not isinstance(raw_entry, dict):
        return ()
    targets = raw_entry.get("targets")
    if not isinstance(targets, list):
        return ()
    return tuple(t for t in targets
                 if isinstance(t, str) and TARGET_RE.match(t))


def _validate_doc(raw: object) -> tuple[list[dict], list[PluginIssue], bool]:
    """Validate a parsed registry document (spec §3.1). Returns
    (entries, issues, valid). registry-wide invalid ⇒ ([], [], False).
    Single validator shared by load_registry and _revalidate (DRY)."""
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        logger.warning("plugin registry unsupported schema_version")
        return [], [], False
    seeded = raw.setdefault("seeded_defaults", [])
    if (not isinstance(seeded, list)
            or not all(isinstance(x, str) and NAME_RE.match(x) for x in seeded)
            or len(set(seeded)) != len(seeded)):   # NAME_RE + uniqueness
        logger.warning("plugin registry seeded_defaults malformed")
        return [], [], False
    plugins = raw.get("plugins")
    if not isinstance(plugins, list):
        return [], [], False

    entries: list[dict] = []
    issues: list[PluginIssue] = []
    for entry in plugins:
        if _entry_error(entry) is not None:
            nm = entry.get("name") if isinstance(entry, dict) else "?"
            issues.append(PluginIssue(
                name=str(nm), target=None, stage="registry",
                reason_code="entry_invalid",
                artifact_id=(entry.get("artifact_id")
                             if isinstance(entry, dict) else None),
                scoped_targets=_own_targets(entry),
            ))
            continue
        entries.append(entry)

    # Uniqueness: name is the PK — collisions skip BOTH entries (§3.1).
    by_name: dict[str, list[dict]] = {}
    for e in entries:
        by_name.setdefault(e["name"], []).append(e)
    kept_ids: set[int] = set()
    for name, group in by_name.items():
        if len(group) > 1:
            for e in group:
                issues.append(PluginIssue(
                    name=name, target=None, stage="registry",
                    reason_code="duplicate_name",
                    artifact_id=e.get("artifact_id"),
                    scoped_targets=_own_targets(e),   # each entry's OWN
                ))
        else:
            kept_ids.add(id(group[0]))
    # Preserve original file order for kept entries.
    ordered = [e for e in entries if id(e) in kept_ids]

    # (target, effective manifest name) uniqueness — spec §2.1. The effective
    # runtime name of an owned entry is its manifest_name; of an unowned
    # entry, its name. Collision invalidates the OWNED entrant(s) only.
    by_rt: dict[tuple[str, str], list[dict]] = {}
    for e in ordered:
        eff = e.get("manifest_name") or e["name"]
        for t in e.get("targets", []):
            by_rt.setdefault((t, eff), []).append(e)
    dropped: set[int] = set()
    for (t, eff), group in by_rt.items():
        if len(group) <= 1:
            continue
        for e in group:
            if e.get("owner") is not None and id(e) not in dropped:
                dropped.add(id(e))
                issues.append(PluginIssue(
                    name=e["name"], target=t, stage="registry",
                    reason_code="manifest_name_collision",
                    artifact_id=e.get("artifact_id"),
                    scoped_targets=_own_targets(e)))
    if dropped:
        ordered = [e for e in ordered if id(e) not in dropped]

    # #923: the EFFECTIVE-target projection, LAST — after every identity
    # decision above, so `kept_ids`, `dropped` and `_own_targets` still compare
    # the raw objects the collision passes built their lists from.
    #
    # An operator-installed plugin does not reach a worker (the operator's
    # decision on #923, 2026-09-10). The stored target is NOT removed from the
    # operator's file: `raw["plugins"]` is untouched here and nothing on a read
    # path writes the registry. A strip made through the live entry/raw alias
    # would be persisted by the next unrelated `save_registry` — after which
    # the next validation emits no row at all and the restriction disappears
    # silently — and a save placed inside this reader would make an unrelated
    # READ rewrite the operator's configuration.
    #
    # What IS projected is a shallow COPY carrying a new target list, so every
    # consumer of `entries` (the resolver, verify, health regeneration, the
    # event and callback reconcilers, the setup seams, the pinned resolver)
    # agrees by construction rather than by each remembering to call a
    # predicate. `raw` stays the mutation authority; the mutating tools all
    # reach their entry through `raw["plugins"]`.
    projected: list[dict] = []
    for e in ordered:
        ignored = ignored_executor_targets(e)
        if not ignored:
            projected.append(e)
            continue
        copy = dict(e)
        copy["targets"] = [t for t in e.get("targets", []) if t not in ignored]
        projected.append(copy)
        for t in ignored:
            issues.append(PluginIssue(
                name=e["name"], target=t, stage="registry",
                reason_code=IGNORED_EXECUTOR_TARGET,
                # The row diagnoses an ASSIGNMENT, not a download: with the
                # entry's artifact id in the fingerprint a routine re-pin would
                # re-announce the identical unchanged restriction.
                artifact_id=None,
                # EMPTY on purpose, and this is what keeps the worker
                # launchable. `_resolve_from` carries an entry issue into a
                # SPECIFIC target's result only when the target is in this set,
                # and a launch is refused on ANY issue in
                # that result. The field is the set of resolutions this issue
                # makes incomplete, which for a report-only row is none: every
                # target the entry still serves resolves fully.
                scoped_targets=(),
                detail=t))
    return projected, issues, True


def load_registry(path: Path = REGISTRY_PATH) -> RegistryData:
    if not Path(path).is_file():
        return RegistryData(raw={"schema_version": SCHEMA_VERSION,
                                 "seeded_defaults": [], "plugins": []})
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("plugin registry unreadable (%s): %s", path, exc)
        return RegistryData(raw={}, valid=False)
    entries, issues, valid = _validate_doc(raw)
    return RegistryData(raw=raw if isinstance(raw, dict) else {},
                        entries=entries, entry_issues=issues, valid=valid)


def save_registry(data: RegistryData, path: Path = REGISTRY_PATH) -> None:
    """Atomic write. `data.raw` is the document of record (unknown fields
    preserved) AND the mutation authority: a caller changing an entry must
    change it in raw['plugins'] before saving.

    #923: `data.entries` is the EFFECTIVE READ view, not a live alias. Most
    entries are still the raw objects, but one carrying a worker target Casa
    does not serve is a shallow COPY with that target absent (see
    `_validate_doc`), so a mutation written through an element of `entries`
    can be silently lost. Every mutating tool already reaches its entry
    through raw['plugins']."""
    from atomic_io import atomic_write_text  # lazy: not needed at build time
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(Path(path),
                      json.dumps(data.raw, indent=2, sort_keys=False) + "\n")


def _revalidate(data: RegistryData) -> None:
    """Refresh data.entries/entry_issues/valid to reflect data.raw. Entries
    are the EFFECTIVE READ view of raw['plugins'] (#923: an entry with an
    ignored worker target is a shallow copy) — see `save_registry`."""
    entries, issues, valid = _validate_doc(data.raw)
    data.entries, data.entry_issues, data.valid = entries, issues, valid


def unassign_target(entry: dict, target: str) -> None:
    """Keep profile keys a subset of targets, even on the last unassignment."""
    entry["targets"] = [t for t in entry["targets"] if t != target]
    profiles = entry.get("profiles")
    if isinstance(profiles, dict):
        profiles.pop(target, None)
        if not profiles:
            del entry["profiles"]


def apply_owned_swap(*, slug: str, new_entries: "list[dict]",
                     registry_path: Path = REGISTRY_PATH,
                     unassign_from: tuple[str, ...] = (),
                     ) -> "tuple[list[dict], RegistryData]":
    """The spec's "one atomic registry swap" (§3.2b) for a bundle transaction.

    Loads the registry, CAPTURES then REMOVES every entry owned by
    `specialist:<slug>`, appends `new_entries`, revalidates, and REFUSES
    (raises `ValueError("owned_swap_invalid: ...")`) if any new entry would
    land in `entry_issues` (or be dropped by validation) — a swap must never
    publish a malformed owned entry. On success it saves atomically and
    returns `(before_entries, data)`; `before_entries` are independent copies
    suitable for a later rollback restore. One function serves install
    (before=[]), upgrade (before=old owned set), uninstall (new_entries=[]),
    and rollback (new_entries=prior owned set)."""
    import copy

    registry_path = Path(registry_path)
    data = load_registry(registry_path)
    # Whole-branch G: refuse to mutate over an unreadable/invalid registry.
    # load_registry returns valid=False for an unparseable file (raw={}) OR a
    # structurally-invalid document. Reconstructing owned entries on top of
    # that would DROP every pre-existing (operator-owned) entry and re-save a
    # partial registry as if it were authoritative — the swap must fail closed
    # with a typed error and touch nothing instead.
    if not data.valid:
        raise ValueError("owned_swap_invalid: registry_invalid")
    raw = data.raw if isinstance(data.raw, dict) else {}
    plugins = raw.get("plugins")
    if not isinstance(plugins, list):
        plugins = []
    owner = f"specialist:{slug}"
    before_entries = [copy.deepcopy(e) for e in plugins
                      if isinstance(e, dict) and entry_owner(e) == owner]
    kept = [e for e in plugins
            if not (isinstance(e, dict) and entry_owner(e) == owner)]
    # An upgrade or rollback can also publish an empty owned set.
    if unassign_from:
        for entry in kept:
            if isinstance(entry, dict) and entry.get("name") in unassign_from:
                unassign_target(entry, owner)
    kept.extend(copy.deepcopy(e) for e in new_entries)
    raw["plugins"] = kept
    # Whole-branch L: a successful owned swap for a slug clears any prior
    # quarantine flag — the operator has just re-established a valid owned set
    # (install/upgrade/rollback) or removed it (uninstall), so the stale
    # `quarantined_bundles` entry must not linger in the health report.
    qlist = raw.get("quarantined_bundles")
    if isinstance(qlist, list) and slug in qlist:
        raw["quarantined_bundles"] = [s for s in qlist if s != slug]
    raw.setdefault("schema_version", SCHEMA_VERSION)
    raw.setdefault("seeded_defaults", [])
    data.raw = raw
    _revalidate(data)

    # Refuse if any new entry is malformed/collided (flagged as an issue) or
    # was dropped by validation (e.g. a duplicate-name collision drops both).
    new_names = {e.get("name") for e in new_entries if isinstance(e, dict)}
    surviving = {e.get("name") for e in data.entries}
    bad: set[str] = set()
    for issue in data.entry_issues:
        if issue.name in new_names:
            bad.add(f"{issue.name}:{issue.reason_code}")
    for nm in new_names:
        if nm not in surviving:
            bad.add(f"{nm}:dropped")
    if not data.valid:
        bad.add("registry_invalid")
    if bad:
        raise ValueError(f"owned_swap_invalid: {', '.join(sorted(bad))}")

    save_registry(data, registry_path)
    return before_entries, data


def seed_defaults(data: RegistryData,
                  default_path: Path = DEFAULT_REGISTRY_PATH) -> bool:
    """§3.1 default seeding without resurrection. A default is added ONLY if
    its name is absent from BOTH plugins and seeded_defaults; every seeded
    name is appended to seeded_defaults permanently. Returns True if mutated."""
    try:
        defaults = json.loads(Path(default_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    present = {e.get("name") for e in data.raw.get("plugins", [])
               if isinstance(e, dict)}
    seeded = data.raw.setdefault("seeded_defaults", [])
    mutated = False
    for entry in defaults.get("plugins", []):
        name = entry.get("name")
        if not name or name in present or name in seeded:
            continue
        data.raw.setdefault("plugins", []).append(dict(entry))
        seeded.append(name)
        mutated = True
    if mutated:
        _revalidate(data)
    return mutated


@dataclass(frozen=True)
class ResolvedPlugin:
    name: str
    artifact_id: str
    path: str
    version: str
    manifest: dict
    # spec §2: the plugin's manifest-declared name for an OWNED entry (e.g.
    # "mtg" for registry name "mtg.mtg"); "" for unowned entries and any
    # call site with nothing to thread (test fixtures; a resumed engagement
    # recorded before this field existed, tools.py:_resolution_from_recorded).
    # Task 5 threads it through the resume path too (tools.py:
    # _resolution_from_recorded reads `pa["manifest_name"]`; the two
    # plugin_artifacts-recording sites write it) so a resumed session
    # reproduces the exact runtime identity the original launch used. Use
    # runtime_name(rp), not this field directly, to get the effective
    # runtime identity.
    manifest_name: str = ""
    # S8: the profile NAME the entry's ``profiles`` map holds for the target
    # this resolution was made for — ``None`` for a target-less
    # ``resolve_all()``, for an unprofiled target, and for every call site
    # that threads nothing. The profile's TOOL LIST is never stored here: it
    # is read from a manifest at options-build time (plugin_grants.profile_plan).
    profile: "str | None" = None


def runtime_name(rp: "ResolvedPlugin") -> str:
    """The ONE accessor for a resolved plugin's effective runtime identity
    (Task 5): its manifest_name if owned, else its registry name."""
    return rp.manifest_name or rp.name


@dataclass
class ResolutionResult:
    registry_valid: bool
    plugins: list[ResolvedPlugin] = field(default_factory=list)
    issues: list[PluginIssue] = field(default_factory=list)
    warnings: list[PluginIssue] = field(default_factory=list)
    # D2 (v0.74.0): the snapshot generation this resolution was computed
    # against — consumers (Agent binding snapshots, the mutation's post-reload
    # check) detect an intervening reload instead of grading stale state.
    generation: int = 0


@dataclass(frozen=True)
class _Snapshot:
    registry: RegistryData
    registry_path: Path
    store_root: Path
    # D2 (v0.74.0): the monotonic generation is a FIELD of the frozen
    # snapshot — published in the same single `_snapshot = …` assignment, so
    # no reader can observe a new snapshot with an old generation (the old
    # separate `_generation` global was itself a torn pair).
    generation: int = 0
    # (name, artifact_id) -> reason_code | None (None == deep-valid).
    validation: dict[tuple[str, str], str | None] = field(default_factory=dict)


_snapshot: _Snapshot | None = None
# r2-B2 (v0.74.0): reload_snapshot runs on worker threads (the mutation tools
# hold the asyncio _PLUGIN_TOOLS_LOCK, but the manual-edit seam reload_full
# does NOT serialize with them at this layer) — the generation
# read-modify-write must be a critical section or two concurrent reloads can
# publish the same generation, defeating the intervening-reload fence.
# threading.Lock (not asyncio) because every caller is in a to_thread context.
_RELOAD_LOCK = threading.Lock()


def snapshot_generation() -> int:
    """The current snapshot's monotonic generation (bumped by every
    reload_snapshot). Reads the one published snapshot object. Fail-closed
    by design: _current() lazily publishes via the real reload_snapshot, so
    None is only reachable through a NON-publishing test stub — which must
    publish a snapshot itself (or stub this function) rather than get a
    silent 0 (Sol diff-review: a 0 fallback made the mutation generation
    fence order-dependently false-green in tests)."""
    return _current().generation


def reload_snapshot(*, registry_path: Path = REGISTRY_PATH,
                    store_root: Path = STORE_ROOT) -> None:
    """§3.9 mutation-sequencing seam: refresh the in-memory snapshot from
    disk BEFORE agents are reconstructed. reload_full and every registry-
    mutating tool call this; nothing else re-reads the registry file.

    Sol F1: deep validation (full checksum, plugin_store.artifact_verdict)
    runs HERE, once per referenced artifact per snapshot, cached — resolve_for
    never checksums.

    r2-B2 (v0.74.0): the ENTIRE load/deep-validate/publish sequence is
    serialized under _RELOAD_LOCK so concurrent reloads can never publish
    duplicate generations; the snapshot itself is published by one
    assignment of a frozen object."""
    import plugin_store  # local import: plugin_store imports this module
    global _snapshot
    with _RELOAD_LOCK:
        reg = load_registry(registry_path)
        validation: dict[tuple[str, str], str | None] = {}
        if reg.valid:
            for entry in reg.entries:
                key = (entry["name"], entry["artifact_id"])
                path = Path(store_root) / entry["name"] / entry["artifact_id"]
                if not path.is_dir():
                    validation[key] = "artifact_missing"
                else:
                    # Sol R2-1: the ONE deep validator — identity vs the ENTRY
                    # (name/repo/revision/subdir/artifact_id) + checksum.
                    validation[key] = plugin_store.artifact_verdict(
                        path,
                        name=entry["name"],
                        repo=entry["source"]["repo"],
                        revision=entry["source"]["revision"],
                        subdir=entry["source"].get("subdir", ""),
                        artifact_id=entry["artifact_id"],
                        manifest_name=entry.get("manifest_name"),
                    )
        _snapshot = _Snapshot(
            registry=reg, registry_path=Path(registry_path),
            store_root=Path(store_root),
            generation=(_snapshot.generation + 1
                        if _snapshot is not None else 1),
            validation=validation)


def _current() -> _Snapshot:
    if _snapshot is None:
        reload_snapshot()
    return _snapshot


def snapshot_registry() -> RegistryData:
    return _current().registry


def published_snapshot():
    """The snapshot currently published, or ``None`` when none has been —
    WITHOUT publishing one. S8's live lookups read through this so that an
    options build or a mutation core never publishes a snapshot as a side
    effect: the resolver and the mutation sequencer own publication."""
    return _snapshot


# (generation, hosts) of the snapshot the hosts were last read for.
_picture_hosts: tuple[int, frozenset[str]] = (0, frozenset())


def picture_hosts() -> frozenset[str]:
    """The hosts the installed plugins name for the pictures of a reply
    (``casa.pictureHosts``, ``plugin_store.manifest_picture_hosts``): one
    set for the install, read once per published snapshot. Every plugin the
    snapshot resolves counts, whatever its targets; an invalid declaration
    names nothing. Empty while no snapshot is published; never publishes
    one."""
    global _picture_hosts
    snap = _snapshot
    if snap is None:
        return frozenset()
    generation, hosts = _picture_hosts
    if generation == snap.generation:
        return hosts
    import plugin_store  # local import: plugin_store imports this module
    named: dict[str, list[str]] = {}
    for plugin in _resolve_from(snap, None).plugins:
        try:
            declared = plugin_store.manifest_picture_hosts(plugin.manifest)
        except plugin_store.StoreError as exc:
            logger.warning("plugin %s names no picture host: %s", plugin.name, exc)
            continue
        for host in declared:
            named.setdefault(host, []).append(plugin.name)
    now = frozenset(named)
    if now != hosts:
        logger.info("pictures in a reply may come from: %s",
                    ", ".join(f"{host} ({', '.join(sorted(set(named[host])))})"
                              for host in sorted(named)) or "no host")
    _picture_hosts = (snap.generation, now)
    return now


def is_skill_file(role: str, path: str) -> bool:
    """Whether *path* is a file in the ``skills/`` folder of a plugin the
    published snapshot gives an agent of *role*: an entry with a target of
    that role, in any tier, whose artifact passed its check.

    It is what lets an agent ``Read`` the files of its own plugins' skills
    (``hooks.make_path_scope_hook_v2``): after a conversation is summarised
    the CLI hands a long skill back cut short and names its ``SKILL.md`` as
    the place to read the rest, and a skill may point at files beside it.
    *path* is the absolute path as the hook receives it. A path with a link
    and ``..`` in it can be read two ways: the system follows the link
    first, a reader may fold the ``..`` away first. Claude Code 2.1.357
    folds and trims a path before the hook sees it and opens the folded
    one; the check does not rely on that. A path the two readings resolve
    differently is no skill file, so the file judged here is the file that
    is opened under either; nor is a path that starts or ends with white
    space or U+FEFF, which a reader may trim. Nothing is opened, no
    snapshot is published, and nothing is raised: a hook that raises
    decides nothing, and the read would then go ahead unjudged."""
    snap = _snapshot
    if (snap is None or not isinstance(role, str) or not role
            or not isinstance(path, str) or not os.path.isabs(path)
            or path != path.strip().strip("\ufeff")):
        return False
    try:
        if not snap.registry.valid:
            return False
        real = os.path.realpath(path)
        if (os.path.realpath(os.path.normpath(path)) != real
                or not os.path.isfile(real)):
            return False
        for entry in snap.registry.entries:
            if not any(isinstance(t, str) and t.partition(":")[2] == role
                       for t in entry.get("targets", [])):
                continue
            key = (entry["name"], entry["artifact_id"])
            # the same verdict a resolution reads: None is a checked artifact
            if snap.validation.get(key, "artifact_missing") is not None:
                continue
            # Only the artifact folder is resolved: a ``skills`` that is
            # itself a link out of the artifact then holds no skill file.
            artifact = os.path.realpath(os.path.join(
                snap.store_root, entry["name"], entry["artifact_id"]))
            if real.startswith(os.path.join(artifact, "skills") + os.sep):
                return True
    except Exception:  # noqa: BLE001 — an answer, never a raise (see above)
        return False
    return False


def snapshot_store_root() -> Path:
    """The store root the published snapshot was built against — what an
    options build or a mutation core reads a LIVE artifact's manifest from
    (S8 profile plans), so a test that reloads against a private store is
    honoured. Never publishes: with no snapshot it is the configured root."""
    snap = _snapshot
    return snap.store_root if snap is not None else STORE_ROOT


def _resolve_entry(entry: dict, snap: "_Snapshot", target: str | None,
                   ) -> tuple[ResolvedPlugin | None, PluginIssue | None]:
    """Returns (plugin, issue) — plugin XOR issue."""
    name = entry["name"]
    artifact_id = entry["artifact_id"]
    store_root = snap.store_root
    deep = snap.validation.get((name, artifact_id), "artifact_missing")
    if deep is not None:   # cached artifact_verdict result (Sol F1/R2-1):
        return None, PluginIssue(name=name, target=target, stage="resolve",
                                 reason_code=deep,
                                 artifact_id=artifact_id)
    path = Path(store_root) / name / artifact_id
    try:
        manifest = json.loads(
            (path / ".claude-plugin" / "plugin.json")
            .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # Raced-away since snapshot load — treat as invalid, never partial.
        return None, PluginIssue(name=name, target=target, stage="resolve",
                                 reason_code="artifact_invalid",
                                 artifact_id=artifact_id)
    profiles = entry.get("profiles")
    profile = (profiles.get(target)
               if target is not None and isinstance(profiles, dict) else None)
    return ResolvedPlugin(
        name=name, artifact_id=artifact_id, path=str(path),
        version=str(manifest.get("version", entry.get("version", ""))),
        manifest=manifest,
        manifest_name=entry.get("manifest_name") or name,
        profile=profile,
    ), None


def _resolve_from(snap: "_Snapshot", target: str | None) -> ResolutionResult:
    reg = snap.registry
    if not reg.valid:
        return ResolutionResult(registry_valid=False,
                                generation=snap.generation)
    result = ResolutionResult(registry_valid=True, generation=snap.generation)
    for issue in reg.entry_issues:   # stage="registry"; Sol F2 + R2-2:
        # attribution rides on the issue's OWN scoped_targets, captured at
        # validation time from its own raw entry — never name-matched.
        if target is None:
            result.issues.append(issue)
        elif target in issue.scoped_targets:
            result.issues.append(PluginIssue(
                name=issue.name, target=target, stage=issue.stage,
                reason_code=issue.reason_code, artifact_id=issue.artifact_id,
                scoped_targets=issue.scoped_targets))
    for entry in reg.entries:
        if target is not None and target not in entry.get("targets", []):
            continue
        plugin, issue = _resolve_entry(entry, snap, target)
        if plugin is not None:
            result.plugins.append(plugin)
        if issue is not None:
            result.issues.append(issue)
    return result


def _resolve(target: str | None) -> ResolutionResult:
    return _resolve_from(_current(), target)


def resolve_for(target: str) -> ResolutionResult:
    return _resolve(target)


def resolve_all() -> ResolutionResult:
    return _resolve(None)


def pinned_resolver():
    """A resolver bound to ONE snapshot, for callers whose correctness depends
    on every read describing the same registry (#454).

    ``resolve_all`` / ``resolve_for`` each re-read the published snapshot, so a
    caller that resolves several targets in one pass — the trigger, callback and
    event reconcilers all do — can have a ``reload_snapshot`` land between two of
    them. The pass then composes generation A's manifests with generation B's
    assignment authority, and the overlay it swaps in can publish a route
    generation B removed. Binding the snapshot once removes the window rather
    than detecting it afterwards; the generation guard downstream stays as the
    safety net for any pass built on an unpinned seam.

    The returned callable carries:

    * ``generation`` — the pinned snapshot's monotonic generation;
    * ``entries()`` — that snapshot's registry entries, so the assignment
      authority the callback and event reconcilers read through their own
      ``entries`` seam rides the SAME pin (it used to be an independent
      ``snapshot_registry()`` read, pinned to nothing at all).

    The snapshot is captured HERE, when the pass begins — not lazily on first
    use, which would reintroduce the window for a pass that resolves nothing
    before reading ``entries()``.
    """
    snap = _current()

    def resolve(target: "str | None" = None) -> ResolutionResult:
        return _resolve_from(snap, target)

    resolve.generation = snap.generation           # type: ignore[attr-defined]
    resolve.entries = lambda: list(snap.registry.entries)  # type: ignore[attr-defined]
    return resolve
