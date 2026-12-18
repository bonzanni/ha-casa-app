"""Bundle-op journal + boot reconciliation with quarantine semantics
(design spec §3.1).

Every specialist-bundle mutation (install/upgrade/rollback/uninstall, Task 10)
journals its FULL before-state to `<ops_dir>/<slug>.<opid>.json` BEFORE any
durable mutation — fsynced (file AND directory) so a crash mid-write never
leaves a torn journal that looks complete. `reconcile_boot` runs before the
plugin snapshot loads (the boot hook in `plugin_boot.py`) and restores
consistency from whatever it finds:

- an **in-progress** journal is rolled back from its captured before-state
  (registry entries, tuple/sidecar files, consent-ack records) then unlinked;
- a journal whose payload reached `state == "complete"` (crash between the
  complete-write and the unlink) is pruned WITHOUT rollback — the op already
  finished, undoing it would be the bug;
- a journal whose FILENAME parses but whose payload is corrupt, fails strict
  structural validation, OR whose rollback itself fails (e.g. a malformed ack
  record) is quarantined: that slug's owned registry entries are removed and
  the slug is flagged, then the journal is renamed `.quarantined` (never
  deleted — forensics);
- a journal whose filename does not even parse quarantines EVERY owned
  registry entry (deterministic worst case — there is no slug to trust).

This is degrade-and-boot, matching `plugin_boot`'s philosophy: one specialist
must not brick the house. `reconcile_boot` itself never raises; its caller
still wraps the call (belt-and-suspenders) per the boot-hook contract.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import uuid

import yaml
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import plugin_registry

logger = logging.getLogger(__name__)

OPS_DIR = Path("/config/specialists/.ops")
SPECIALISTS_DIR = Path("/config/specialists")
ACKS_PATH = Path("/data/specialist_install_acks.json")

SCHEMA_VERSION = 1

# Slug encoded in the FILENAME (outside the corruptible payload) so a corrupt
# journal still identifies its slug for selective quarantine (Sol r4).
JOURNAL_NAME_RE = re.compile(
    r"^(?P<slug>[a-z0-9][a-z0-9-]{0,31})\.(?P<opid>[0-9a-f]{32})\.json$"
)

# #838: what `_fsync_write` leaves behind when a process dies between its open
# and its os.replace. ONE rule, because two consumers must agree on it: boot's
# pre-scan sweep DELETES such a file, and `recovery_debt` must therefore not
# report it as debt — a copy of this pattern is how the fence would come to
# refuse every specialist mutation over residue boot throws away.
JOURNAL_TMP_RE = re.compile(r"\.tmp-[0-9a-f]{32}$")

# The fixed set of bare filenames a bundle transaction may ever record in
# `before.tuple_files` — written ONLY under specialists_dir/<slug>/, never a
# caller- or payload-supplied path (containment against traversal).
TUPLE_FILENAMES = frozenset({
    "active.yaml", "desired.yaml", "active.prior.yaml",
    "owned-plugins.yaml", "owned-plugins.desired.yaml",
    "owned-plugins.prior.yaml",
    # #339/#346 (Sol round-2): the pending prior-rotation journal
    # InstanceDir.commit_desired_to_active leaves behind when a rotation
    # fails or crashes. A bundle commit's copy step overwrites it, so
    # compensation must restore (or re-remove) it with the rest of the
    # tuple state or a compensated crash discards the pending rotation.
    "active.yaml.rollback-tmp",
    # #810 (INV-SPEC-011): the sidecar's pending-rotation temporary, the twin
    # of the tuple temporary above — written and promoted (or discarded) with
    # it by InstanceDir._commit_core, so a compensation must restore or
    # re-remove it with the rest of the pair or a compensated crash leaves
    # the two halves of one pending rotation in different states.
    "owned-plugins.yaml.rollback-tmp",
    # #331 (Sol r7-2): the pending-receipt marker travels WITH the pending
    # tuple — an activating retry clears it, and if that retry's sequencer
    # fails, compensation must restore the marker alongside desired.yaml or
    # the boot sweep falls back to newest-by-mtime and can retain the wrong
    # root's receipt while sweeping the only resumable one.
    "pending-receipt.json",
})

# Task 11 reads this after every boot to surface reconciliation results in
# the plugin-health report.
last_boot_reconcile_actions: list[dict] = []


def _fsync_write(path: Path, data: str) -> None:
    # Whole-branch K: write a temp file + fsync + os.replace (atomic rename) +
    # dir fsync, NEVER O_TRUNC in place. An in-place truncate-then-write means a
    # crash mid-`complete()` tears the payload — `reconcile_boot` then fails
    # strict validation and QUARANTINES a slug whose op had already FINISHED.
    # os.replace makes the on-disk journal flip atomically between two intact
    # states, so a crash leaves either the old bytes or the new bytes, never a
    # torn hybrid.
    tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            # P2-6: a single os.write() may write fewer bytes than requested
            # (a "short write"), silently truncating the journal — the exact
            # torn-payload state os.replace was chosen to avoid. Loop until the
            # whole buffer is on the fd before fsync/replace.
            buf = memoryview(data.encode("utf-8"))
            while buf:
                buf = buf[os.write(fd, buf):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        # A crash mid-write leaves NO orphan temp (and never touches `path`).
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _dump(payload: dict) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


# #372 (D9): instance-tuple-shaped capture filenames — the only entries of
# `before.tuple_files` the sanitizer below rewrites. Sidecars and the
# pending-receipt marker never carry config snapshots.
_CAPTURED_TUPLE_FILES = frozenset({
    "active.yaml", "desired.yaml", "active.prior.yaml",
    "active.yaml.rollback-tmp",
})


def _names_for_root(root: str, *, declared: "dict | None",
                    specialists_dir: Path) -> "set[str] | None":
    """#966: one root's declared secret names — from the journal's CARRIED
    declarations when it has them, else by reading the content-addressed store.

    The carried form exists because the store read is not available wherever
    this runs, and it can fail for reasons that have nothing to do with the
    data's secrecy: the incoming root is not in the store until the transaction
    publishes it, that publish is not fsynced so a crash can lose it, and a
    present directory can fail its own digest equation. Each of those returns
    ``None`` — "I could not classify these keys" — which the caller correctly
    reads as "treat every one of them as secret", and which the restore then
    wrote over files the failed transaction never opened.

    A carried entry is strictly MORE information than the read, never less: it
    is produced by `_declared_secret_names_for_root` itself, or read off a
    component whose root-digest equation was checked, at a point where the
    answer WAS available — and it is recorded in the journal so every later
    consumer, boot replay included, gets that same answer."""
    from specialist_install import _declared_secret_names_for_root
    if declared is not None:
        carried = declared.get(root)
        if isinstance(carried, (list, tuple, set, frozenset)) and all(
                isinstance(n, str) for n in carried):
            return set(carried)
    return _declared_secret_names_for_root(root, specialists_dir=specialists_dir)


def _captured_secret_union(*, op: str, target_root: str, tuple_root: object,
                           specialists_dir: Path,
                           declared: "dict | None" = None) -> "set[str] | None":
    """#372 (D9): the secret-name union a captured tuple snapshot is
    sanitized against — the capture's own root schema, plus (for install/
    upgrade ops) the incoming target root's schema. ``None`` means fail
    closed: strip every key (unloadable/tampered schema, unusable root, or —
    r7 amendment — an install/upgrade journal without a usable target_root,
    the pre-provenance journal shape).

    #966: each half resolves through `_names_for_root`, so a journal that
    CARRIES its declarations answers from them and never depends on the store
    being readable at the moment the sanitizer runs. The union is still taken
    per file against that file's OWN root — `active.yaml` and `desired.yaml`
    can belong to different generations, and merging their declarations would
    strip a key out of the snapshot whose own schema does not declare it."""
    if not isinstance(tuple_root, str) or not tuple_root:
        return None
    union = _names_for_root(
        tuple_root, declared=declared, specialists_dir=specialists_dir)
    if union is None:
        return None
    union = set(union)
    if op in ("install", "upgrade"):
        if not isinstance(target_root, str) or not target_root:
            return None
        incoming = _names_for_root(
            target_root, declared=declared, specialists_dir=specialists_dir)
        if incoming is None:
            return None
        union |= incoming
    return union


def _sanitize_captured_tuple_files(
    tuple_files: "dict[str, str | None]", *, op: str, target_root: str,
    specialists_dir: Path, declared: "dict | None" = None,
) -> "dict[str, str | None]":
    """#372 (D9): one sanitizer for BOTH journal ends — applied when a capture
    is serialized (a new journal never holds plaintext or a secret-derived
    digest at any moment of its life) and again when any journal restores
    (covering pre-fix journals already on disk). Idempotent: an honest or
    already-sanitized payload passes through byte-identically; an unparseable
    tuple payload becomes the minimal sentinel tombstone (fail closed)."""
    from personality_binding import PRE_GUARD_SENTINEL

    sanitized: "dict[str, str | None]" = {}
    for filename, content in tuple_files.items():
        if content is None or filename not in _CAPTURED_TUPLE_FILES:
            sanitized[filename] = content
            continue
        try:
            payload = yaml.safe_load(content)
        except yaml.YAMLError:
            payload = None
        if not isinstance(payload, dict):
            sanitized[filename] = yaml.safe_dump({
                "api_version": "casa.instance-tuple/v1",
                "binding": {"effective_config_digest": PRE_GUARD_SENTINEL},
                "config_snapshot": {}, "config_digest": PRE_GUARD_SENTINEL,
            }, sort_keys=False)
            logger.warning(
                "bundle journal (op=%s): unparseable captured %s replaced by "
                "a sentinel tombstone (#372)", op, filename)
            continue
        snapshot = payload.get("config_snapshot")
        stripped = False
        if snapshot and not isinstance(snapshot, dict):
            payload["config_snapshot"] = {}
            stripped = True
        elif isinstance(snapshot, dict) and snapshot:
            union = _captured_secret_union(
                op=op, target_root=target_root,
                tuple_root=payload.get("root"), specialists_dir=specialists_dir,
                declared=declared)
            if union is None:
                union = set(snapshot)
            kept = {k: v for k, v in snapshot.items() if k not in union}
            if len(kept) != len(snapshot):
                payload["config_snapshot"] = kept
                stripped = True
        # #372 (both reviewers, diff r1): key-stripping alone misses the
        # v0.137 sanitized shape — a secret-free snapshot whose digests were
        # computed over the original secret-bearing mapping. Check the digest
        # equation on BOTH fields unconditionally; any disagreement (or an
        # undigestable snapshot) tombstones. A sentinel already in place is
        # left as-is (idempotent).
        if not stripped:
            from personality_binding import compute_effective_config_digest
            binding = payload.get("binding")
            binding_digest = (binding.get("effective_config_digest")
                              if isinstance(binding, dict) else None)
            # Diff r2 (both reviewers): the idempotence exemption applies only
            # when BOTH fields are already sentinels — a sentinel in one field
            # must not shield a stale secret-derived digest in the other.
            both_sentineled = (
                payload.get("config_digest") == PRE_GUARD_SENTINEL
                and (binding_digest == PRE_GUARD_SENTINEL
                     or not isinstance(binding, dict)))
            if not both_sentineled:
                try:
                    expected = compute_effective_config_digest(
                        payload.get("config_snapshot") or {})
                except Exception:  # noqa: BLE001 — undigestable: fail closed
                    expected = None
                if (expected is None
                        or payload.get("config_digest") != expected
                        or (isinstance(binding, dict)
                            and binding_digest != expected)):
                    stripped = True
        if stripped:
            payload["config_digest"] = PRE_GUARD_SENTINEL
            binding = payload.get("binding")
            if isinstance(binding, dict):
                binding["effective_config_digest"] = PRE_GUARD_SENTINEL
            sanitized[filename] = yaml.safe_dump(payload, sort_keys=False)
            logger.warning(
                "bundle journal (op=%s): stripped secret-union key(s) from "
                "captured %s and tombstoned its digests (#372)", op, filename)
        else:
            sanitized[filename] = content
    return sanitized


def lossy_capture_files(
    tuple_files: "dict[str, str | None]", *, op: str, target_root: str,
    declared: "dict | None",
) -> "tuple[str, ...]":
    """#975: the captured tuple files whose journalled copy LOSES a saved
    setting — a key the file holds as a plain value that only the INCOMING
    component declares secret, so the capture sanitizer removes it and no
    restore could ever put it back.

    Only an install or an upgrade unions an incoming root into the sanitizer, so
    only they can lose a setting this way; every other op sanitizes a file
    against its own root alone. Reads the PLAINTEXT capture it is handed and the
    carried declarations, never the store: a root the map does not carry is not
    classified here (the door that produced the map refuses one before any
    journal exists). Returns sorted filenames — names only, no value and no
    digest, so recording it keeps the #372 D9a rule."""
    if op not in ("install", "upgrade") or not target_root or not declared:
        return ()
    incoming = declared.get(target_root)
    if incoming is None:
        return ()
    lossy = []
    for filename, content in tuple_files.items():
        if content is None or filename not in _CAPTURED_TUPLE_FILES:
            continue
        try:
            payload = yaml.safe_load(content)
        except yaml.YAMLError:
            continue
        if not isinstance(payload, dict):
            continue
        snapshot = payload.get("config_snapshot")
        root = payload.get("root")
        if not isinstance(snapshot, dict) or not snapshot or not isinstance(root, str):
            continue
        own = declared.get(root)
        if own is None:
            continue
        if set(snapshot) & (set(incoming) - set(own)):
            lossy.append(filename)
    return tuple(sorted(lossy))


def begin(op: str, slug: str, *, before_entries: list[dict],
          before_tuple_files: dict[str, "str | None"],
          ack_records: list[dict], receipt_digest: str = "",
          consent_identity: str = "", target_root: str = "",
          specialists_dir: "Path | None" = None,
          declared_secret_names: "dict | None" = None,
          before_assignments: "dict | None" = None,
          ops_dir: Path = OPS_DIR) -> Path:
    """Write `<slug>.<uuid4hex>.json` with the full before-state, fsynced
    (file AND directory). Returns the journal path.

    Whole-branch I: the payload also records `consent_identity` (the computed
    install/upgrade consent identity string) and `target_root` (the target
    generation's root string, `component_id@version#root_digest`) — provenance
    a forensic reader (or a future selective boot reconcile) needs to know
    exactly which approved artifact this op was landing. Additive: both default
    to "" and `_valid_payload` tolerates their absence on pre-I journals.

    #966: two more, in the same additive shape. `specialists_dir` is the tree
    the CAPTURE is sanitized against — it used to be read off the module global
    while `op` and `target_root`, the sanitizer's other two inputs, were
    parameters; a caller working in another tree recorded a capture classified
    against a store its own restore would never read. `declared_secret_names`
    maps each root this capture needs to that root's declared secret names,
    resolved by the caller at a point where the answer was available and
    recorded here so every later consumer — runtime compensation and boot
    replay alike — classifies the snapshot the same way. Both default to the
    prior behaviour: the module global, and a store read that fails closed."""
    ops_dir = Path(ops_dir)
    ops_dir.mkdir(parents=True, exist_ok=True)
    path = ops_dir / f"{slug}.{uuid.uuid4().hex}.json"
    # #372 (D9a): captures are sanitized BEFORE they are serialized — the
    # journal file itself must never hold a snapshot's secret-union keys or a
    # digest computed over them, at any moment of its life.
    declared_secret_names = {
        root: sorted(names) for root, names in (declared_secret_names or {}).items()}
    # #975: classified from the PLAINTEXT capture, before it is sanitized below —
    # after sanitizing, a stripped key is indistinguishable from an absent one.
    lossy = lossy_capture_files(
        before_tuple_files, op=op, target_root=target_root,
        declared=declared_secret_names)
    before_tuple_files = _sanitize_captured_tuple_files(
        dict(before_tuple_files), op=op, target_root=target_root,
        specialists_dir=Path(specialists_dir if specialists_dir is not None
                             else SPECIALISTS_DIR),
        declared=declared_secret_names)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "op": op,
        "slug": slug,
        "state": "in-progress",
        "before": {
            "registry_entries": before_entries,
            "tuple_files": before_tuple_files,
            "ack_records": ack_records,
        },
        "receipt_digest": receipt_digest,
        "consent_identity": consent_identity,
        "target_root": target_root,
        # #966: NAMES, never values. Which keys a component DECLARES secret is
        # schema — it ships in the component's own config-schema.json — so this
        # holds neither plaintext nor a secret-derived digest, and it is
        # precisely the datum the sanitizer needs in order to REMOVE those keys.
        "declared_secret_names": declared_secret_names,
        "steps_done": [],
    }
    if before_assignments:
        payload["before"]["assignments"] = before_assignments
    if lossy:
        # #975: filenames only. Written in the journal's FIRST write, before any
        # mutation, and never changed after — it names the files no restore may
        # write, whether or not the transaction changes them, so there is no
        # write it has to be ordered against.
        payload["lossy_tuple_files"] = list(lossy)
    _fsync_write(path, _dump(payload))
    return path


def mark_step(journal_path: Path, step: str) -> None:
    journal_path = Path(journal_path)
    payload = json.loads(journal_path.read_text(encoding="utf-8"))
    payload.setdefault("steps_done", []).append(step)
    _fsync_write(journal_path, _dump(payload))


def complete(journal_path: Path) -> None:
    """Mark the journal complete (fsynced) THEN unlink. A crash between the
    two leaves a `state == "complete"` file on disk — `reconcile_boot` prunes
    that without rolling back (the op already finished)."""
    journal_path = Path(journal_path)
    payload = json.loads(journal_path.read_text(encoding="utf-8"))
    payload["state"] = "complete"
    _fsync_write(journal_path, _dump(payload))
    journal_path.unlink()


class ActivationUnknown(Exception):
    """#975: whether a reclassifying upgrade's new version is active cannot be
    established from `active.yaml`; nothing may be restored until it can."""


@dataclass(frozen=True)
class BundleTxn:
    """The rollback half of a bundle transaction — reusable by boot
    reconciliation (below) and by Task 10's in-process compensation path."""

    journal_path: Path
    slug: str
    before_entries: list[dict]
    before_tuple_files: dict
    ack_records: list[dict]
    removed_artifact_ids: tuple[str, ...] = ()
    new_artifact_ids: tuple[str, ...] = ()
    # #676 (INV-TOOL-007): did this transaction actually run the owned-plugin
    # swap? `before_entries` alone cannot answer it — a pending/error upgrade
    # sets it to the UNCHANGED owned set (spec §3.4), so a caller reading it as
    # "the entries this op removed" would warn about surviving plugin data
    # after an operation that removed nothing. Only a transaction that swapped
    # has removal candidates at all. Default False is the fail-closed answer:
    # a constructor that does not say it swapped is treated as one that did
    # not, which can only under-claim.
    owned_swap_committed: bool = False
    # #676 (INV-TOOL-007): the owned-plugin NAMES this swap dropped — present
    # in the pre-swap owned set, absent from the set that replaced it. The
    # success payloads disclose exactly these, so the field records the answer
    # at the one moment it is authoritative (inside the atomic swap), rather
    # than re-deriving it from `before_entries` afterwards — which is the
    # PRE-swap set for every op and only equals the removed set for an
    # uninstall. Default () is the fail-closed answer: a constructor that does
    # not say what it dropped is treated as having dropped nothing, which can
    # only under-claim.
    removed_owned_names: tuple[str, ...] = ()
    # #1677: the mirror — the owned-plugin NAMES this swap added, present in
    # the set it published and absent from the pre-swap one. The sequencer
    # resets the callback consents and spool of both lists. Like the field
    # above it is never written to the journal file: boot replay rebuilds its
    # transaction without either. Default () resets nothing.
    added_owned_names: tuple[str, ...] = ()
    # #372 (D9b): provenance the restore-side sanitizer needs. Defaults are
    # the fail-closed shape — a constructor that does not thread them gets
    # all-keys stripping for any secret-bearing capture, never plaintext.
    op: str = ""
    target_root: str = ""
    # #966: the declared secret names this transaction resolved for every root
    # its capture needs, carried so the restore classifies the snapshot the
    # same way the capture did — whatever the content store can be read for by
    # the time the restore runs. Default {} keeps the prior store read and its
    # fail-closed answer, which is what a pre-#966 journal gets.
    declared_secret_names: "dict" = field(default_factory=dict)
    registry_path: Path = plugin_registry.REGISTRY_PATH
    specialists_dir: Path = SPECIALISTS_DIR
    acks_path: Path = ACKS_PATH
    agents_specialists_dir: Path = Path("/config/agents/specialists")
    # #975: the captured tuple files whose journalled copy lost a saved setting
    # to the incoming component's secret declarations (`lossy_capture_files`,
    # recorded by `begin`). No restore writes one of these. Only the upgrade the
    # operator's 2026-09-29 ruling allows can carry any — every other lossy
    # capture is refused before its journal exists. Default () is today's
    # behaviour, which is what every other transaction and a pre-#975 journal get.
    lossy_tuple_files: "tuple[str, ...]" = ()
    before_assignments: dict = field(default_factory=dict)

    def activation_kept(self) -> bool:
        """#975: has this reclassifying upgrade already made its new version
        active? Then the version it replaced cannot be restored whole — its
        saved plain value is now a secret no journal may hold — so the new
        version is kept and the failure reported instead of undone.

        Read off the file it names: the `root` recorded in `active.yaml` is the
        incoming root exactly when the upgrade's `os.replace` of that file has
        happened, and the installed root before it. The door admits a lossy
        capture only when those two differ, so the answer is a fact on disk,
        correct after a crash at any point, where a step mark could lag or lead
        the write it records. Raises `ActivationUnknown` when the file cannot
        be read, or names neither root: after activation the restore would
        remove a retained prior the capture recorded as absent, so a guess in
        either direction can lose a setting — the caller undoes nothing and
        leaves the journal standing for a later attempt. A transaction with no
        lossy capture never reads the file and always answers False."""
        if not self.lossy_tuple_files or self.op != "upgrade" or not self.target_root:
            return False
        installed_root = None
        try:
            captured = yaml.safe_load(self.before_tuple_files.get("active.yaml") or "")
            if isinstance(captured, dict):
                installed_root = captured.get("root")
        except yaml.YAMLError:
            pass
        active = Path(self.specialists_dir) / self.slug / "active.yaml"
        try:
            doc = yaml.safe_load(active.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise ActivationUnknown(
                f"{self.slug}: active.yaml cannot be read ({exc})") from exc
        root = doc.get("root") if isinstance(doc, dict) else None
        if root == self.target_root:
            return True
        if isinstance(root, str) and root == installed_root:
            return False
        raise ActivationUnknown(
            f"{self.slug}: active.yaml names neither the installed nor the "
            f"incoming version ({root!r})")

    def finish_forward(self) -> None:
        """#975: the one piece of the kept upgrade that is still owed when its
        journal is completed without a restore. The commit writes the new active
        FIRST and only then promotes the outgoing tuple — a byte copy carrying
        the reclassified setting as a plain value — into `active.prior.yaml` and
        strips it there. A process that dies, or a promotion that fails, between
        those steps leaves that plain copy in the rollback temporary, and the
        next commit would promote it unstripped. So: complete the pending
        rotation, then sanitize the retained prior with the SAME per-file rule a
        capture uses (its own root's declarations plus the incoming root's, from
        the carry). Idempotent; a no-op when the commit already did both.
        Raises on any failure, so a caller keeps the journal for the next try."""
        from atomic_io import atomic_write_text
        from personality_binding import InstanceDir
        from specialist_materialize import MATERIALIZE_LOCK

        slug_dir = Path(self.specialists_dir) / self.slug
        prior = slug_dir / "active.prior.yaml"
        with MATERIALIZE_LOCK:
            InstanceDir(slug_dir).complete_pending_rotation()
            if not prior.is_file():
                return
            content = prior.read_text(encoding="utf-8")
            cleaned = _sanitize_captured_tuple_files(
                {"active.prior.yaml": content}, op="upgrade",
                target_root=self.target_root,
                specialists_dir=Path(self.specialists_dir),
                declared=dict(self.declared_secret_names or {}))["active.prior.yaml"]
            if cleaned != content:
                atomic_write_text(prior, cleaned, mode=0o600)

    def rollback_disk(self) -> None:
        """Restore the registry entries, tuple/sidecar files, and consent-ack
        records captured in `before` to their recorded destinations. Sync —
        callers running in async contexts dispatch it to a thread."""
        from specialist_install_consent import SpecialistInstallAckStore

        # 1. Registry entries: drop anything currently owned by this slug,
        # reinsert the recorded before-entries, save.
        data = plugin_registry.load_registry(self.registry_path)
        # Whole-branch G: never reconstruct a partial registry on top of an
        # unreadable/invalid one — that would drop every non-owned entry and
        # re-save a truncated doc as authoritative. Raise so boot
        # reconciliation routes to the quarantine path (reconcile_boot's
        # rollback try/except) instead of saving partial data.
        if not data.valid:
            raise ValueError("registry_invalid: refusing to roll back over an "
                             "unreadable/invalid registry")
        raw = data.raw if isinstance(data.raw, dict) else {}
        plugins = raw.get("plugins")
        if not isinstance(plugins, list):
            plugins = []
        kept = [e for e in plugins
                if not (isinstance(e, dict) and
                        plugin_registry.entry_owner(e) == f"specialist:{self.slug}")]
        # A delayed boot replay must leave later assignments to other roles alone.
        target = f"specialist:{self.slug}"
        for entry in kept:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                continue
            saved = self.before_assignments.get(entry["name"])
            if saved and target not in entry["targets"]:
                entry["targets"].insert(saved["index"], target)
                if saved["profile"] is not None:
                    entry.setdefault("profiles", {})[target] = saved["profile"]
        kept.extend(self.before_entries)
        raw["plugins"] = kept
        data.raw = raw
        plugin_registry.save_registry(data, self.registry_path)

        # 2. Tuple/sidecar files: write recorded content back; delete files
        # recorded as absent (content is None). Sol diff r1 (#490): steps 2/2b
        # run under MATERIALIZE_LOCK — the reconcile pass re-reads the active
        # tuple under that lock immediately before materializing, so an
        # unlocked rollback could interleave (reconcile reads a still-present
        # active → rollback removes tuple AND symlink → reconcile materializes
        # its stale read), resurrecting the orphan symlink this step removes.
        # Serialized, either order converges: reconcile-first is undone by the
        # rollback's removal; rollback-first leaves no active for reconcile to
        # materialize. No caller holds the lock here (the lifecycle's
        # sync-phase handlers call rollback_disk from except blocks after
        # their `with MATERIALIZE_LOCK:` scopes exited; the tool compensation
        # thread and boot reconciliation never take it).
        from specialist_materialize import MATERIALIZE_LOCK, resolve_material_content_dir
        # #372 (D9b): every restore — runtime compensation AND boot recovery —
        # re-runs the capture sanitizer, so a journal written by pre-fix code
        # (or with unusable provenance) restores stripped-and-tombstoned
        # state, never plaintext or a secret-derived digest. Idempotent for
        # captures D9a already sanitized.
        # #975: a capture that lost a saved setting is never written back. The
        # only transaction carrying one is the reclassifying upgrade, and its
        # window before activation writes neither of the files it can name
        # (`active.yaml`, `active.prior.yaml` — the door completed any pending
        # rotation first), so leaving them alone IS restoring them exactly.
        restored_tuple_files = _sanitize_captured_tuple_files(
            {name: content for name, content in self.before_tuple_files.items()
             if name not in self.lossy_tuple_files}, op=self.op,
            target_root=self.target_root,
            specialists_dir=Path(self.specialists_dir),
            declared=dict(self.declared_secret_names or {}))
        with MATERIALIZE_LOCK:
            slug_dir = Path(self.specialists_dir) / self.slug
            for filename, content in restored_tuple_files.items():
                target = slug_dir / filename
                if content is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")

            # 2b (#490). Fresh install (no prior active tuple): the op-symlink
            # created by materialization has no prior generation to fall back
            # to — remove it and GC its contained content dir, or every later
            # reload re-discovers the slug through the surviving symlink while
            # the roles overlay (rebuilt from the rolled-back index) no longer
            # carries it, and the specialist fails every reload until removed
            # by hand. An upgrade rollback keeps the symlink: the slug stays
            # installed and the self-heal reconcile re-materializes from the
            # restored active tuple. Containment-gated exactly like the
            # materializer's own GC: only THIS slug's `.{slug}.material-<hex>`
            # target inside the agents dir is ever rmtree'd; anything else is
            # unlinked only.
            if self.before_tuple_files.get("active.yaml") is None:
                agents_dir = Path(self.agents_specialists_dir)
                link = agents_dir / self.slug
                if link.is_symlink():
                    content_dir = resolve_material_content_dir(link, agents_dir)
                    link.unlink(missing_ok=True)
                    if content_dir is not None:
                        shutil.rmtree(content_dir, ignore_errors=True)

        # 3. Consent-ack records: slug-scoped delta re-insert (never a
        # whole-map rewrite — see SpecialistInstallAckStore.restore_records).
        SpecialistInstallAckStore(self.acks_path).restore_records(
            self.ack_records)


def quarantine(slug: str, *,
                registry_path: Path = plugin_registry.REGISTRY_PATH) -> bool:
    """Remove every registry entry owned by `slug` and flag the slug in the
    registry raw doc's `quarantined_bundles` list (surfaced by health,
    Task 11). Returns True when the quarantine was durably persisted; False
    when it was skipped because the registry is invalid (#372, Sol diff r3 —
    a skip is not durable quarantine, and callers must not treat it as
    success)."""
    registry_path = Path(registry_path)
    data = plugin_registry.load_registry(registry_path)
    # Whole-branch G: never save a reconstructed partial doc over an
    # unreadable/invalid registry — that would discard the original bytes (and
    # any non-owned entries a schema-invalid doc still holds). An invalid
    # registry already fails closed (resolve returns registry_valid=False, so
    # NOTHING resolves — the owned entries are already unreachable); persisting
    # a truncated `{quarantined_bundles: [...]}` would only make it worse.
    if not data.valid:
        logger.warning(
            "quarantine(%s): registry is invalid — skipping save (already "
            "fails closed)", slug)
        return False
    raw = data.raw if isinstance(data.raw, dict) else {}
    plugins = raw.get("plugins")
    if isinstance(plugins, list):
        raw["plugins"] = [
            e for e in plugins
            if not (isinstance(e, dict) and
                    plugin_registry.entry_owner(e) == f"specialist:{slug}")
        ]
    qlist = raw.setdefault("quarantined_bundles", [])
    if slug not in qlist:
        qlist.append(slug)
    data.raw = raw
    plugin_registry.save_registry(data, registry_path)
    return True


def quarantine_all(*,
                    registry_path: Path = plugin_registry.REGISTRY_PATH) -> bool:
    """Deterministic worst case: an unparseable journal filename carries no
    trustworthy slug, so every owner-bearing entry is removed and every
    owning slug flagged."""
    registry_path = Path(registry_path)
    data = plugin_registry.load_registry(registry_path)
    # Whole-branch G: same guard as quarantine() — an invalid registry already
    # fails closed; do not overwrite it with a reconstructed partial doc.
    if not data.valid:
        logger.warning(
            "quarantine_all: registry is invalid — skipping save (already "
            "fails closed)")
        return False
    raw = data.raw if isinstance(data.raw, dict) else {}
    plugins = raw.get("plugins")
    slugs: set[str] = set()
    if isinstance(plugins, list):
        kept = []
        for e in plugins:
            owner = plugin_registry.entry_owner(e) if isinstance(e, dict) else None
            if owner is not None:
                slugs.add(owner.split(":", 1)[1])
                continue
            kept.append(e)
        raw["plugins"] = kept
    qlist = raw.setdefault("quarantined_bundles", [])
    for s in sorted(slugs):
        if s not in qlist:
            qlist.append(s)
    data.raw = raw
    plugin_registry.save_registry(data, registry_path)
    return True


# #543 — journal classification verdicts. ONE authority: `reconcile_boot` acts
# on these, and `persona_install.persona_references` asks the same function
# whether a journal can still put an override binding back on disk. The two
# used to carry independent copies of the rule, which is exactly how they
# disagreed (Terra/Sol diff r1+r2).
JOURNAL_IGNORED = "ignored"          # not a journal this loop owns at all
JOURNAL_UNPARSEABLE = "unparseable"  # name does not parse -> quarantine_all
JOURNAL_INVALID = "invalid"          # shape/state invalid -> quarantine (never replayed)
JOURNAL_UNREADABLE = "unreadable"    # the file itself could not be READ
JOURNAL_COMPLETE = "complete"        # finished -> pruned WITHOUT rollback
JOURNAL_REPLAY = "replay"            # the ONLY class whose captures are restored

# #543 (Sol+Terra diff r3): UNREADABLE is a distinct verdict because its two
# consumers must answer it DIFFERENTLY, and collapsing it into either one is a
# defect. At boot it is fail-closed like an invalid journal — a read error used
# to make the payload invalid, which quarantined the slug, and an in-progress
# journal exists precisely because its mutation may have left registry and
# tuple state mid-transition, so continuing past it would let a half-completed
# specialist load. For the persona reference scan it is the opposite of
# "restores nothing": the same file may read fine at boot and replay its
# capture, so removal must refuse.


def classify_journal(path: Path) -> "tuple[str, str | None, dict | None]":
    """Classify one file in the ops directory as `(verdict, slug, payload)`.

    This is the single implementation of "what would boot do with this file":
    `reconcile_boot` dispatches on the verdict, and the persona reference scan
    (persona_install) reads the one verdict that restores anything. Keeping both on this
    function is the point — an independent copy of the rule is what let the
    reference scan refuse removals for journals boot would only quarantine.

    A file that cannot be READ is `JOURNAL_UNREADABLE`, never silently one of
    the other classes — see the verdict list for why its two consumers must
    treat it differently."""
    if path.name.endswith(".quarantined"):
        return JOURNAL_IGNORED, None, None
    # Sol diff r4: a `.tmp-<hex>` write temporary is DELETED by the sweep above
    # before this loop runs, so it normally never reaches here at all. When
    # that delete FAILS, the pre-feature code fell through to the
    # unparseable-name branch and quarantined everything — drastic, but it is
    # the established fail-closed behaviour for an ops directory that cannot be
    # cleaned, and this refactor is not the place to soften it. Classifying it
    # `IGNORED` would have quietly changed that.
    match = JOURNAL_NAME_RE.match(path.name)
    if match is None:
        return JOURNAL_UNPARSEABLE, None, None
    slug = match.group("slug")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return JOURNAL_UNREADABLE, slug, None
    except ValueError:
        payload = None
    if not _valid_payload(payload, slug):
        return JOURNAL_INVALID, slug, None
    if payload["state"] == "complete":
        return JOURNAL_COMPLETE, slug, payload
    return JOURNAL_REPLAY, slug, payload


# #838 (INV-SPEC-014) — the verdicts under which a journal standing in the ops
# directory would make the next boot damage a generation committed AFTER it.
# REPLAY restores its capture over that generation; INVALID and UNREADABLE make
# boot quarantine the slug, dropping its owned rows; UNPARSEABLE carries no
# trustworthy slug and makes boot quarantine EVERY owned entry there is.
# COMPLETE (pruned) and IGNORED (skipped) resolve without restoring or removing
# anything, so they are not debt.
DEBT_VERDICTS = frozenset({
    JOURNAL_REPLAY, JOURNAL_INVALID, JOURNAL_UNREADABLE, JOURNAL_UNPARSEABLE,
})


def recovery_debt(*, ops_dir: Path = OPS_DIR) -> "list[dict]":
    """#838 (INV-SPEC-014): every entry in *ops_dir* whose boot disposition
    would damage a specialist generation committed after it —
    ``[{"slug": str | None, "journal": str | None, "verdict": str}]``, ordered
    by entry name. ``slug is None`` means the damage is not attributable to one
    slug (boot's ``quarantine_all``) and therefore concerns every slug.

    This is a READER. It never writes, deletes, repairs or completes anything:
    the debt is boot's to resolve, and a fence that resolved it by completing a
    journal it had not replayed would break P1-1 at every writer.

    `classify_journal` is the authority (#543), never copied — the whole reason
    the same function answers boot and the persona reference scan is that three
    consumers of one rule cannot drift apart. The only thing decided here is
    which of its verdicts are DEBT, and that follows boot's own dispositions:

    * a write temporary is skipped, because boot's pre-scan sweep DELETES it
      (`JOURNAL_TMP_RE`, the same constant that sweep reads). Named residual: if
      that unlink fails, boot falls through to classification and the
      unparseable name quarantines every owned row — including a generation
      admitted here. Refusing every specialist mutation, for every slug,
      whenever a process died mid-write is the worse trade.
    * an entry positively established as NOT a regular file is skipped, because
      boot's own scan skips it (`if not path.is_file(): continue`); leaving it
      in would be a refusal a restart could never clear.
    * but "could not tell" is never read as "not there": a listed entry whose
      stat fails for any reason other than having vanished is debt, and so is an
      ops directory that cannot be enumerated. An ops directory that is simply
      ABSENT is a real answer — boot would find nothing there either.

    Never raises. An unreadable directory is reported as debt rather than as an
    exception so that the fence and the report cannot disagree about it.
    """
    ops_dir = Path(ops_dir)
    rows: "list[dict]" = []
    try:
        entries = sorted(ops_dir.iterdir())
    except FileNotFoundError:
        return rows
    except OSError as exc:
        logger.warning("recovery_debt: %s could not be listed (%s); treating it "
                       "as recovery debt", ops_dir, exc)
        return [{"slug": None, "journal": None, "verdict": JOURNAL_UNREADABLE}]
    for path in entries:
        if JOURNAL_TMP_RE.search(path.name):
            continue
        try:
            st = os.stat(path)
        except FileNotFoundError:
            continue          # gone between the listing and the stat
        except OSError as exc:
            match = JOURNAL_NAME_RE.match(path.name)
            logger.warning("recovery_debt: %s could not be examined (%s); "
                           "treating it as recovery debt", path, exc)
            rows.append({"slug": match.group("slug") if match else None,
                         "journal": path.name, "verdict": JOURNAL_UNREADABLE})
            continue
        if not stat.S_ISREG(st.st_mode):
            continue          # boot's scan skips it too
        verdict, slug, _payload = classify_journal(path)
        if verdict in DEBT_VERDICTS:
            rows.append({"slug": slug, "journal": path.name, "verdict": verdict})
    return rows


def _valid_payload(payload: Any, slug: str) -> bool:
    """Strict, jsonschema-shaped structural validation (spec §3.1): schema
    shape, `payload["slug"] == filename slug`, and tuple-path containment —
    every `before.tuple_files` key must be one of the fixed journalled filenames (TUPLE_FILENAMES).
    Never raises — any unexpected shape is simply invalid."""
    try:
        if not isinstance(payload, dict):
            return False
        if payload.get("schema_version") != SCHEMA_VERSION:
            return False
        if not isinstance(payload.get("op"), str) or not payload["op"]:
            return False
        if payload.get("slug") != slug:
            return False
        if payload.get("state") not in ("in-progress", "complete"):
            return False
        # #966: additive and optional, exactly like `consent_identity` and
        # `target_root` before it — absent means a pre-#966 journal, which
        # keeps the store read and its fail-closed answer. Present means a
        # mapping of root string to a list of declared secret NAMES; anything
        # else is a malformed journal, not a journal to guess at.
        declared = payload.get("declared_secret_names")
        if declared is not None:
            if not isinstance(declared, dict):
                return False
            for root, names in declared.items():
                if not isinstance(root, str) or not root:
                    return False
                if not isinstance(names, list) or not all(
                        isinstance(n, str) for n in names):
                    return False
        # #975: additive and optional in the same way — absent means nothing
        # was lossy (or a pre-#975 journal). Present: a list of the fixed tuple
        # filenames, nothing else.
        lossy = payload.get("lossy_tuple_files")
        if lossy is not None:
            if not isinstance(lossy, list) or not all(
                    isinstance(n, str) and n in TUPLE_FILENAMES for n in lossy):
                return False
        before = payload.get("before")
        if not isinstance(before, dict):
            return False
        entries = before.get("registry_entries")
        if not isinstance(entries, list) or not all(
            isinstance(e, dict) for e in entries
        ):
            return False
        assignments = before.get("assignments", {})
        if not isinstance(assignments, dict) or (assignments and payload["op"] != "uninstall"):
            return False
        for saved in assignments.values():
            if (not isinstance(saved, dict) or not isinstance(saved.get("index"), int)
                    or saved["index"] < 0 or "profile" not in saved
                    or saved["profile"] is not None and not isinstance(saved["profile"], str)):
                return False
        tuple_files = before.get("tuple_files")
        if not isinstance(tuple_files, dict):
            return False
        for key, value in tuple_files.items():
            if key not in TUPLE_FILENAMES:
                return False
            if value is not None and not isinstance(value, str):
                return False
        ack_records = before.get("ack_records")
        if not isinstance(ack_records, list) or not all(
            isinstance(r, dict) for r in ack_records
        ):
            return False
        # Whole-branch I (additive): when present these provenance fields must
        # be strings; absent (old journals) is tolerated.
        for key in ("consent_identity", "target_root"):
            value = payload.get(key)
            if value is not None and not isinstance(value, str):
                return False
        return True
    except Exception:  # noqa: BLE001 — strict validation must never raise
        return False


def _quarantine_remove(path: Path) -> None:
    """#372 (diff r1, both reviewers): a quarantined journal's FILE is deleted
    once the registry-level quarantine is durable — "kept until next boot" is
    no confidentiality bound on a box that never reboots, and the captured
    before-bytes can hold pre-guard plaintext and digests. The registry flag,
    the log line, and the reconcile actions list carry the diagnostics."""
    logger.warning(
        "deleting quarantined journal file %s (#372); the registry "
        "quarantine flag carries the diagnostic state", path.name)
    path.unlink(missing_ok=True)


RECEIPTS_DIR = Path("/config/specialists/.receipts")


def _reconcile_journals(ops_dir: Path, *, registry_path: Path,
                        specialists_dir: Path, acks_path: Path,
                        agents_specialists_dir: Path,
                        actions: list[dict]) -> None:
    """The journal half of `reconcile_boot`: sweep terminal `.ops` residue,
    then classify and dispose of every journal file, appending to *actions*.

    #950: extracted so the receipt and staging age sweeps can run AFTER it
    from a single call site. The contents are unchanged — the whole point of
    the extraction is that the disposition rules did not move, only the
    moment at which the sweeps observe the tree they act on."""
    # #372 (D8): sweep terminal .ops residue BEFORE the scan.
    # - `_fsync_write`'s `<name>.tmp-<hex>` survives a hard kill between open
    #   and replace; its unrecognized filename would otherwise hit the
    #   quarantine_all arm below and drop every healthy specialist (Sol
    #   design r3). No journal writer is live during this boot oneshot.
    # - A `.quarantined` file from an EARLIER boot is skipped permanently by
    #   every recovery path, and its before.tuple_files can embed pre-guard
    #   digests and plaintext — delete it. Files quarantined DURING this run
    #   keep their one-boot diagnostic window and die at the next boot. The
    #   registry-level quarantine flag is untouched either way.
    for path in sorted(ops_dir.iterdir()):
        if not path.is_file():
            continue
        if JOURNAL_TMP_RE.search(path.name):
            try:
                path.unlink()
                logger.warning(
                    "deleted crash-orphaned journal temporary %s (#372)", path.name)
                actions.append({"slug": None, "action": "deleted_journal_tmp"})
            except OSError:
                logger.exception("could not delete journal temporary %s", path)
        elif path.name.endswith(".quarantined"):
            try:
                path.unlink()
                logger.warning(
                    "deleted quarantined journal file %s from an earlier boot "
                    "(#372); the registry quarantine flag is unaffected",
                    path.name)
                actions.append(
                    {"slug": None, "action": "deleted_quarantined_journal"})
            except OSError:
                logger.exception("could not delete quarantined journal %s", path)

    for path in sorted(ops_dir.iterdir()):
        if not path.is_file():
            continue
        # #543: the name/shape/state rules live in classify_journal, which the
        # persona reference scan reads too — the actions below are this loop's
        # own, the CLASSIFICATION is shared, so neither side can drift.
        verdict, slug, payload = classify_journal(path)
        if verdict == JOURNAL_IGNORED:
            continue
        if verdict == JOURNAL_UNREADABLE:
            # Sol+Terra diff r3: this MUST quarantine, as it always did — a
            # read error used to make the payload invalid and take the branch
            # below. An unreadable in-progress journal may be covering a
            # half-completed transaction, and continuing past it would let the
            # unchanged registry snapshot load that specialist for this boot.
            logger.warning("journal %s could not be read; quarantining %s",
                           path.name, slug)
            verdict = JOURNAL_INVALID

        if verdict == JOURNAL_UNPARSEABLE:
            try:
                persisted = quarantine_all(registry_path=registry_path)
            except Exception:  # noqa: BLE001 — degrade-and-boot
                logger.exception(
                    "quarantine_all failed for unparseable journal %s; the "
                    "journal file is retained so the next boot retries", path)
                continue  # #372 (Sol diff r2): delete only after durability
            if not persisted:  # #372 (Sol diff r3): a skipped save is not durable
                continue
            _quarantine_remove(path)
            actions.append({"slug": None, "action": "quarantine_all"})
            continue

        if verdict == JOURNAL_INVALID:
            try:
                persisted = quarantine(slug, registry_path=registry_path)
            except Exception:  # noqa: BLE001 — degrade-and-boot
                logger.exception(
                    "quarantine failed for slug %s; the journal file is "
                    "retained so the next boot retries", slug)
                continue  # #372 (Sol diff r2): delete only after durability
            if not persisted:  # #372 (Sol diff r3): a skipped save is not durable
                continue
            _quarantine_remove(path)
            actions.append({"slug": slug, "action": "quarantine"})
            continue

        if verdict == JOURNAL_COMPLETE:
            # Crash between the complete-write and the unlink: the op
            # already finished — prune WITHOUT rollback.
            path.unlink()
            actions.append({"slug": slug, "action": "pruned_complete"})
            continue

        before = payload["before"]
        txn = BundleTxn(
            journal_path=path,
            slug=slug,
            before_entries=before["registry_entries"],
            before_assignments=before.get("assignments", {}),
            before_tuple_files=before["tuple_files"],
            ack_records=before["ack_records"],
            # #372 (D9b): thread the journal's provenance to the restore-side
            # sanitizer; a pre-provenance journal (both default to "") fails
            # closed there.
            op=payload.get("op") or "",
            target_root=payload.get("target_root") or "",
            # #966: rehydrate the carried declarations. Boot replay rebuilds
            # this transaction from the payload ALONE — the in-process one that
            # held them is long gone — so without this line the restore falls
            # back to a store read that the crash may be exactly why it cannot
            # satisfy, and strips a capture the journal recorded honestly.
            declared_secret_names=(
                payload.get("declared_secret_names")
                if isinstance(payload.get("declared_secret_names"), dict) else {}),
            # #975: the files no restore may write, from the journal's first
            # write — `_valid_payload` has already checked its shape.
            lossy_tuple_files=tuple(payload.get("lossy_tuple_files") or ()),
            registry_path=registry_path,
            specialists_dir=specialists_dir,
            acks_path=acks_path,
            agents_specialists_dir=agents_specialists_dir,
        )
        try:
            kept = txn.activation_kept()
        except ActivationUnknown:
            # #975: restore nothing and quarantine nothing while it is unknown
            # whether the new version is active — either guess can lose a
            # setting. The journal stands (so the slug refuses changes,
            # INV-SPEC-014) and the next boot asks again.
            logger.exception(
                "slug %s: cannot establish whether its upgrade's new version is "
                "active; the journal is retained for the next boot", slug)
            actions.append({"slug": slug, "action": "activation_unknown"})
            continue
        if kept:
            # #975: the reclassifying upgrade had already made its new version
            # active when the process stopped. Keep it: finish the prior's
            # rotation and sanitization, then drop the journal. Never the
            # restore (it would rewrite the old version from a capture that
            # lost a setting) and never the quarantine (it would drop the
            # owned rows of a version that is whole on disk) — a failure keeps
            # the journal, so the next boot tries again.
            try:
                txn.finish_forward()
            except Exception:  # noqa: BLE001 — degrade-and-boot
                logger.exception(
                    "slug %s: the upgraded version is kept, but finishing its "
                    "prior rotation failed; the journal is retained so the next "
                    "boot retries", slug)
                actions.append({"slug": slug, "action": "kept_activated_retry"})
                continue
            path.unlink()
            actions.append({"slug": slug, "action": "kept_activated"})
            continue
        try:
            txn.rollback_disk()
        except Exception:  # noqa: BLE001 — degrade-and-boot
            logger.exception("rollback failed for slug %s; quarantining", slug)
            try:
                persisted = quarantine(slug, registry_path=registry_path)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "quarantine failed for slug %s after rollback failure; "
                    "the journal file is retained so the next boot retries",
                    slug)
                continue  # #372 (Sol diff r2): delete only after durability
            if not persisted:  # #372 (Sol diff r3): a skipped save is not durable
                continue
            _quarantine_remove(path)
            actions.append({"slug": slug, "action": "quarantine"})
            continue

        path.unlink()
        actions.append({"slug": slug, "action": "rolled_back"})


def reconcile_boot(*, ops_dir: Path = OPS_DIR,
                    registry_path: Path = plugin_registry.REGISTRY_PATH,
                    specialists_dir: Path = SPECIALISTS_DIR,
                    acks_path: Path = ACKS_PATH,
                    receipts_dir: Path = RECEIPTS_DIR,
                    personas_dir: "Path | None" = None,
                    agents_specialists_dir: Path = Path(
                        "/config/agents/specialists")) -> list[dict]:
    """Scan EVERY regular file in `ops_dir` (skipping `*.quarantined`) and
    reconcile it per the module docstring. Runs before the plugin snapshot
    loads. Returns `[{slug, action}]` for the health report; also stashed on
    `last_boot_reconcile_actions`. Idempotent — safe to run twice.

    TWO PHASES, IN THIS ORDER (#950): the journal phase first, then the
    receipt and staging age sweeps, whose retention set is therefore read
    from the tree a replay has already restored into. The sweeps run whether
    or not `ops_dir` exists, so the returned `actions` carry the per-journal
    entries first and the two sweep entries last. They run only when the
    journal phase FINISHED, and that is read back off the tree: a journal
    still standing in `ops_dir` (`recovery_debt`) means a replay or a
    quarantine is still owed against it, so both sweeps are deferred to the
    next boot and the deferral is reported in `actions`."""
    global last_boot_reconcile_actions
    ops_dir = Path(ops_dir)
    registry_path = Path(registry_path)
    specialists_dir = Path(specialists_dir)
    acks_path = Path(acks_path)
    actions: list[dict] = []

    # #950: the journal phase runs FIRST, so the receipt and staging age
    # sweeps below observe the tree as it stands AFTER any replay has
    # restored a pending tuple. Deriving the retention set before the
    # replay loop unlinked the receipt (and rmtree'd the staging trees) of
    # a pending candidate whose tuple existed only inside a journal
    # capture; the replay then wrote back a marker naming a receipt that
    # no longer existed, leaving a visible candidate the supported
    # configure re-commit can never finish. Retention must be derived from
    # what LANDED, never from a capture: `rollback_disk` re-runs the #372
    # sanitizer on the way out, so a capture whose tuple is tombstoned
    # restores as a non-live candidate whose receipt must still sweep.
    if ops_dir.is_dir():
        try:
            _reconcile_journals(
                ops_dir, registry_path=registry_path,
                specialists_dir=specialists_dir, acks_path=acks_path,
                agents_specialists_dir=agents_specialists_dir,
                actions=actions)
        except Exception:  # noqa: BLE001 — degrade-and-boot
            # Logged, not acted on: whether the destructive half may run is
            # decided below by reading the directory, not by which failures
            # reached this handler. `reconcile_boot` still never raises —
            # its single production caller is entitled to that.
            logger.exception("journal reconciliation did not complete")

    # #950: the destructive half runs only when the journal phase FINISHED,
    # and that is OBSERVED on the tree rather than inferred from the failures
    # this function happened to catch. Every disposition that completes
    # removes the journal file — rolled back, pruned complete, or durably
    # quarantined — so a file still standing in `ops_dir` means a replay or a
    # quarantine is still owed AGAINST THIS TREE, whether the phase raised,
    # caught a failure and carried on to the next journal, or retained a
    # journal because its quarantine could not be persisted. Sweeping then
    # reclaims the receipt and staging trees that unfinished replay still
    # needs, and the next boot restores a marker naming inputs that are gone:
    # this change's own defect, on its own failure path.
    #
    # `recovery_debt` is the reader, not a second copy of the rule (#543,
    # #838): the same classification that decides what boot replays decides
    # what still stands here, and it answers for the cases a caught exception
    # cannot name — an ops directory that cannot be listed is debt, an absent
    # one is a real answer, and residue that restores and removes nothing (a
    # write temporary, a `.quarantined` file from an earlier boot, an entry
    # boot's own scan skips) is not debt and must not defer reclamation
    # forever.
    #
    # The asymmetry decides the direction: reclamation is disk hygiene and is
    # deferrable — the next boot does it — while a sweep run against a tree a
    # replay has not finished restoring into destroys an operator's saved
    # configuration and nothing recovers it. The deferral is REPORTED, not
    # silent: `plugin_health` surfaces `actions` as `boot_reconcile_actions`,
    # so a boot that declined to reclaim is distinguishable from one that
    # found nothing to do. A boot with no journals at all is debt-free and
    # reclaims exactly as before.
    try:
        debt = recovery_debt(ops_dir=ops_dir)
    except Exception:  # noqa: BLE001 — degrade-and-boot
        # `recovery_debt` is documented never to raise, and this handler does
        # not exist because that is doubted: it exists because
        # `reconcile_boot`'s never-raises guarantee is owed to its caller by
        # THIS function, and must not rest on another function's promise. The
        # rule is the reader's own — "could not tell" is never read as "not
        # there" — so an unobservable directory is an unfinished phase.
        logger.exception("recovery debt could not be read; treating the "
                         "journal phase as unfinished")
        debt = [{"slug": None, "journal": None,
                 "verdict": JOURNAL_UNREADABLE}]
    if debt:
        logger.warning(
            "%d journal(s) still stand in %s after reconciliation; deferring "
            "the receipt and staging age sweeps to the next boot rather than "
            "reclaiming against a tree a replay has not finished restoring "
            "into", len(debt), ops_dir)
        actions.append({"slug": None, "action": "deferred_age_sweeps",
                        "reason": "journal_reconciliation_incomplete"})
        last_boot_reconcile_actions = actions
        return actions

    # Whole-branch N: age-sweep orphan receipt sidecars (an inspect that never
    # committed) on every boot, whether or not there was any journal work
    # above — an install that has never journalled still reclaims. Never
    # raises — a receipts-dir problem must not block boot.
    # #331 (Sol r5-2): a slug with a LIVE pending-configuration candidate
    # keeps its receipt (the configure re-commit requires it) and the staged
    # paths that receipt references, whatever their age — a pending install
    # is durable operator-visible state, not an abandoned flow.
    pending_slugs: set[str] = set()
    try:
        if specialists_dir.is_dir():
            for slug_dir in specialists_dir.iterdir():
                if not slug_dir.is_dir() or not (slug_dir / "desired.yaml").is_file():
                    continue
                # #372 (D3c liveness, Terra design r3): a tombstoned or
                # pre-guard desired is NOT a live pending candidate — its
                # configure re-commit can never succeed, and counting it here
                # would pin its receipt and staging tree through the age
                # sweep forever.
                import specialist_install as _si
                if _si._pre_guard_prior_reason(slug_dir / "desired.yaml") is not None:
                    logger.info(
                        "pending slug %r excluded from receipt retention: its "
                        "desired tuple is pre-guard/tombstoned (#372)",
                        slug_dir.name)
                    continue
                pending_slugs.add(slug_dir.name)
    except OSError:
        pass
    # Sol r6-2: prefer the durable marker naming the EXACT receipt the
    # pending candidate was committed with; newest-per-slug is only the
    # fallback for a pending slug with no readable marker.
    keep_receipt_ids: set[str] = set()
    marker_fallback_slugs: set[str] = set()
    for _slug in pending_slugs:
        marker = specialists_dir / _slug / "pending-receipt.json"
        rid = None
        try:
            import json as _mjson
            raw_marker = _mjson.loads(marker.read_text(encoding="utf-8"))
            if isinstance(raw_marker, dict):
                rid = raw_marker.get("receipt_id")
        except (OSError, ValueError):
            rid = None
        if isinstance(rid, str) and rid:
            keep_receipt_ids.add(rid)
        else:
            marker_fallback_slugs.add(_slug)
    try:
        import specialist_receipt
        swept = specialist_receipt.sweep_aged(
            receipts_dir=receipts_dir, keep_slugs=marker_fallback_slugs,
            keep_receipt_ids=keep_receipt_ids)
        if swept:
            actions.append({"slug": None, "action": "swept_receipts",
                            "count": swept})
    except Exception:  # noqa: BLE001 — degrade-and-boot
        logger.exception("receipt age-sweep failed")

    # #306: age-sweep abandoned STAGING TREES with the same 7-day cutoff —
    # denied/abandoned consent prompts and crashed flows leave full repo
    # copies under the .staging roots (and crash-leaked bundle/CAS staging
    # workspaces) that otherwise grow unbounded on the /config volume.
    try:
        import specialist_install
        if personas_dir is None:
            # #323 (Sol r3): the same env-aware seam every persona consumer
            # resolves through — a call-time default, never a frozen literal.
            from persona_install import installed_personas_root
            personas_dir = installed_personas_root()
        # Staged paths still referenced by a surviving receipt (pending
        # installs kept theirs above) are exempt from the age sweep.
        keep_paths: set[str] = set()
        try:
            import json as _json
            for rp in Path(receipts_dir).iterdir():
                if not (rp.is_file() and rp.suffix == ".json"):
                    continue
                try:
                    raw = _json.loads(rp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(raw, dict):
                    continue
                staged = raw.get("component_staged_path")
                if isinstance(staged, str) and staged:
                    keep_paths.add(staged)
                for row in raw.get("plugins") or []:
                    p = row.get("staged_path") if isinstance(row, dict) else None
                    if isinstance(p, str) and p:
                        keep_paths.add(p)
        except OSError:
            pass
        swept_trees = specialist_install.sweep_staging_aged(roots=(
            specialists_dir / ".staging",
            specialists_dir / ".bundle-staging",
            specialists_dir / "store" / ".staging",
            Path(personas_dir) / ".staging",
        ), keep_paths=keep_paths)
        if swept_trees:
            actions.append({"slug": None, "action": "swept_staging_trees",
                            "count": swept_trees})
    except Exception:  # noqa: BLE001 — degrade-and-boot
        logger.exception("staging-tree age-sweep failed")
    last_boot_reconcile_actions = actions
    return actions
