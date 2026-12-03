"""The docs-corpus verifier.

Every case here was first a manual probe against the real corpus. A clean pass proves
nothing on its own — the point of these is that each check demonstrably bites.
"""
import importlib.util
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

# Loaded by explicit path, not `from scripts import verify_docs`: tests/conftest.py inserts
# the application code root at sys.path[0], and that root contains its OWN `scripts/`
# directory, which shadows the repo-root package. `python -m scripts.verify_docs` from the
# repo root is unaffected — but a test must not depend on sys.path ordering to import the
# thing it is testing.
_spec = importlib.util.spec_from_file_location(
    "casa_verify_docs", Path(__file__).resolve().parents[1] / "scripts" / "verify_docs.py"
)
verify_docs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify_docs)

SOURCEMAP = "\n## Source & test map\n\n<!-- BEGIN SOURCEMAP -->\n<!-- END SOURCEMAP -->\n"
CODE_WINS = "> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.\n"

ENTRY = """
- doc: architecture/turn-loop.md
  summary: How one inbound message becomes one agent turn.
  when_changing: the turn lifecycle or turn timeouts
  covers: [casa/a.py::A.b]
  tests: [tests/test_a.py::test_b]
  related: [doctrine/publishing.md]
"""

SKELETON_MANIFEST = """
- doc: manifest.yaml
  kind: meta
  summary: The publication allowlist.
- doc: README.md
  kind: index
  summary: Routing map.
- doc: llms.txt
  kind: generated
  summary: Generated index.
- doc: doctrine/invariants.md
  kind: generated
  summary: Generated invariant index (families A-B).
- doc: doctrine/invariants-c-d.md
  kind: generated
  summary: Generated invariant index (families C-D).
- doc: doctrine/invariants-e.md
  kind: generated
  summary: Generated invariant index (families E).
- doc: doctrine/invariants-f-j.md
  kind: generated
  summary: Generated invariant index (families F-J).
- doc: doctrine/invariants-k-m.md
  kind: generated
  summary: Generated invariant index (families K-M).
- doc: doctrine/invariants-n-pk.md
  kind: generated
  summary: Generated invariant index (families N-PK).
- doc: doctrine/invariants-pl-pq.md
  kind: generated
  summary: Generated invariant index (families PL-PQ).
- doc: doctrine/invariants-pr-r.md
  kind: generated
  summary: Generated invariant index (families PR-R).
- doc: doctrine/invariants-s.md
  kind: generated
  summary: Generated invariant index (families S).
- doc: doctrine/invariants-t-z.md
  kind: generated
  summary: Generated invariant index (families T-Z).
- doc: doctrine/publishing.md
  summary: What may be written down here.
  when_changing: anything published
- doc: contributing/doc-contract.md
  summary: How to keep this corpus true.
  when_changing: the documentation rules themselves
"""

SKELETON_FILES = {
    "README.md": "# Docs\n\n<!-- BEGIN ROUTING -->\n<!-- END ROUTING -->\n",
    "llms.txt": "",
    "doctrine/invariants.md": "",
    "doctrine/invariants-c-d.md": "",
    "doctrine/invariants-e.md": "",
    "doctrine/invariants-f-j.md": "",
    "doctrine/invariants-k-m.md": "",
    "doctrine/invariants-n-pk.md": "",
    "doctrine/invariants-pl-pq.md": "",
    "doctrine/invariants-pr-r.md": "",
    "doctrine/invariants-s.md": "",
    "doctrine/invariants-t-z.md": "",
    "doctrine/publishing.md": CODE_WINS + SOURCEMAP,
    "contributing/doc-contract.md": CODE_WINS + SOURCEMAP,
}

DOC = {"architecture/turn-loop.md": "# Turn loop\n" + CODE_WINS + SOURCEMAP}


def _corpus(tmp_path: Path, manifest: str = ENTRY, docs: dict[str, str] | None = None,
            *, skeleton: bool = True, stage: bool = True) -> Path:
    """A miniature repo. Real git, because the allowlist's ground truth is git ls-files."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(tmp_path), "config", key, value], check=True)

    files = {**(SKELETON_FILES if skeleton else {}), **(DOC if docs is None else docs)}
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "manifest.yaml").write_text(
        manifest + (SKELETON_MANIFEST if skeleton else "")
    )
    for rel, body in files.items():
        target = tmp_path / "docs" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)

    (tmp_path / "casa").mkdir()
    (tmp_path / "casa" / "a.py").write_text("class A:\n    def b(self):\n        pass\n")
    (tmp_path / "casa" / "conf.yaml").write_text("schema:\n  foo: str\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_b():\n    pass\n")
    if stage:
        subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return tmp_path


# --- anchor primitives ---------------------------------------------------------------

def test_parse_anchor_splits_symbol():
    assert verify_docs.parse_anchor("casa/a.py::C.d") == ("casa/a.py", "C.d")
    assert verify_docs.parse_anchor("casa/a.py") == ("casa/a.py", None)


def test_symbol_exists_resolves_a_nested_method(tmp_path):
    src = tmp_path / "m.py"
    src.write_text("class A:\n    async def b(self):\n        pass\n")
    assert verify_docs.symbol_exists(src, "A.b") is True
    assert verify_docs.symbol_exists(src, "A.c") is False


def test_yaml_key_exists(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("schema:\n  foo: str\n")
    assert verify_docs.yaml_key_exists(cfg, "schema.foo") is True
    assert verify_docs.yaml_key_exists(cfg, "schema.bar") is False


# --- the corpus is clean, and each check bites ----------------------------------------

def test_a_clean_corpus_verifies(tmp_path):
    assert verify_docs.verify(_corpus(tmp_path)) == []


def test_a_dead_symbol_anchor_is_caught(tmp_path):
    root = _corpus(tmp_path, ENTRY.replace("A.b", "A.gone"))
    assert any("A.gone" in p and "does not resolve" in p for p in verify_docs.verify(root))


def test_a_line_number_anchor_is_rejected(tmp_path):
    """Pins INV-DOC-005's enforced core. Red case demonstrated: disabling the line-anchor rejection fails this test."""
    root = _corpus(tmp_path, ENTRY.replace("casa/a.py::A.b", "casa/a.py:12"))
    assert any("line-number anchor" in p for p in verify_docs.verify(root))


def test_an_anchor_outside_the_repository_is_rejected(tmp_path):
    root = _corpus(tmp_path, ENTRY.replace("casa/a.py::A.b", "/etc/passwd"))
    assert any("outside the repository" in p for p in verify_docs.verify(root))


def test_an_untracked_anchor_is_rejected(tmp_path):
    """It would pass locally while being absent from the published commit."""
    root = _corpus(tmp_path, ENTRY.replace("casa/a.py::A.b", "casa/ignored.py"))
    (root / "casa" / "ignored.py").write_text("x = 1\n")
    assert any("not tracked by git" in p for p in verify_docs.verify(root))


def test_a_tracked_file_with_no_manifest_entry_is_caught(tmp_path):
    root = _corpus(tmp_path, docs={**DOC, "architecture/stray.md": "# Stray\n" + SOURCEMAP})
    assert any("stray.md" in p and "not in the manifest" in p for p in verify_docs.verify(root))


def test_a_manifest_entry_git_does_not_track_is_caught(tmp_path):
    """One-directional exactness lets the verifier see a file the pushed commit lacks."""
    root = _corpus(tmp_path)
    ghost = root / "docs" / "architecture" / "ghost.md"
    ghost.write_text("# Ghost\n" + SOURCEMAP)          # created but never staged
    manifest = root / "docs" / "manifest.yaml"
    manifest.write_text(
        manifest.read_text()
        + "\n- doc: architecture/ghost.md\n  summary: s\n  when_changing: w\n"
    )
    assert any("ghost.md" in p and "does not track it" in p for p in verify_docs.verify(root))


def test_a_disallowed_extension_is_rejected(tmp_path):
    root = _corpus(tmp_path, docs={**DOC, "architecture/diagram.png": "\x89PNG\r\n"})
    assert any("diagram.png" in p and "not admitted" in p for p in verify_docs.verify(root))


def test_a_generated_index_gets_the_larger_budget(tmp_path):
    root = _corpus(tmp_path, docs={**DOC, "llms.txt": "x" * 30_000})
    assert verify_docs.verify(root) == []


def test_a_missing_sourcemap_marker_is_caught(tmp_path):
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": "# Turn loop\n" + CODE_WINS})
    assert any("SOURCEMAP" in p and "exactly one" in p for p in verify_docs.verify(root))


def test_reversed_sourcemap_markers_are_caught(tmp_path):
    body = "# T\n<!-- END SOURCEMAP -->\n<!-- BEGIN SOURCEMAP -->\n"
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": body})
    assert any("reversed" in p for p in verify_docs.verify(root))


def test_a_symlinked_doc_is_rejected(tmp_path):
    root = _corpus(tmp_path, docs={})
    target = root / "docs" / "architecture"
    target.mkdir(parents=True, exist_ok=True)
    (target / "turn-loop.md").symlink_to("/etc/passwd")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    assert any("symlink" in p for p in verify_docs.verify(root))


def test_path_traversal_in_the_manifest_is_rejected(tmp_path):
    root = _corpus(tmp_path, ENTRY.replace("architecture/turn-loop.md", "../../etc/passwd"))
    assert any("outside" in p for p in verify_docs.verify(root))


def test_a_duplicate_manifest_entry_is_caught(tmp_path):
    assert any("listed twice" in p for p in verify_docs.verify(_corpus(tmp_path, ENTRY + ENTRY)))


def test_required_fields_are_enforced(tmp_path):
    manifest = "\n- doc: architecture/turn-loop.md\n  covers: []\n"
    problems = verify_docs.verify(_corpus(tmp_path, manifest))
    assert any("`summary` is required" in p for p in problems)
    assert any("`when_changing` is required" in p for p in problems)


def test_a_pipe_in_a_table_rendered_field_is_rejected(tmp_path):
    root = _corpus(tmp_path, ENTRY.replace("the turn lifecycle or turn timeouts", "a | b"))
    assert any("free of `|`" in p for p in verify_docs.verify(root))


def test_a_malformed_kind_does_not_crash(tmp_path):
    """`kind: []` is unhashable and verify() builds sets before per-entry validation."""
    root = _corpus(tmp_path, ENTRY + "  kind: []\n")
    assert any("`kind` must be a string" in p for p in verify_docs.verify(root))


def test_invalid_yaml_is_a_finding_not_a_traceback(tmp_path):
    root = _corpus(tmp_path, "- doc: [unclosed\n", skeleton=False)
    assert any("not valid YAML" in p for p in verify_docs.verify(root))


def test_a_missing_skeleton_is_caught(tmp_path):
    """A manifest holding only its own entry would otherwise pass every other check."""
    root = _corpus(tmp_path, skeleton=False)
    assert any("required by the corpus contract" in p for p in verify_docs.verify(root))


def test_related_must_name_a_document_not_an_index(tmp_path):
    root = _corpus(tmp_path, ENTRY.replace("related: [doctrine/publishing.md]", "related: [llms.txt]"))
    assert any("not a manifested document" in p for p in verify_docs.verify(root))


# --- invariants ----------------------------------------------------------------------

def test_an_invariant_defined_twice_is_caught(tmp_path):
    """Pins INV-DOC-004's enforced core (define-once). Red case demonstrated: disabling the duplicate-definition check fails this test."""
    inv = "**INV-X-001**: one statement.\n"
    manifest = (
        ENTRY.replace("  related: [doctrine/publishing.md]",
                      "  related: []\n  defines_invariants: [INV-X-001]")
        + "\n- doc: architecture/other.md\n  summary: Other.\n  when_changing: else\n"
        + "  defines_invariants: [INV-X-001]\n"
    )
    root = _corpus(tmp_path, manifest, docs={
        "architecture/turn-loop.md": "# T\n" + CODE_WINS + inv + SOURCEMAP,
        "architecture/other.md": "# O\n" + CODE_WINS + inv + SOURCEMAP,
    })
    assert any("defined 2 times" in p for p in verify_docs.verify(root))


def test_an_undefined_invariant_reference_is_caught(tmp_path):
    root = _corpus(tmp_path, docs={
        "architecture/turn-loop.md": "# T\n" + CODE_WINS + "See INV-GHOST-009.\n" + SOURCEMAP,
    })
    assert any("INV-GHOST-009" in p and "never defined" in p for p in verify_docs.verify(root))


def test_a_declaration_mismatch_is_caught_both_ways(tmp_path):
    manifest = ENTRY.replace("  related: [doctrine/publishing.md]",
                             "  related: []\n  defines_invariants: [INV-X-002]")
    root = _corpus(tmp_path, manifest, docs={
        "architecture/turn-loop.md":
            "# T\n" + CODE_WINS + "**INV-X-001**: one statement.\n" + SOURCEMAP,
    })
    problems = verify_docs.verify(root)
    assert any("declares INV-X-002" in p for p in problems)
    assert any("does not declare" in p and "INV-X-001" in p for p in problems)


def test_a_wrapped_invariant_statement_is_caught(tmp_path):
    """It renders TRUNCATED into the generated index — only the definition line is captured.
    Found by reading the generated table, not by reasoning about it."""
    manifest = ENTRY.replace("  related: [doctrine/publishing.md]",
                             "  related: []\n  defines_invariants: [INV-X-001]")
    wrapped = "**INV-X-001**: this statement continues on\nthe following line.\n"
    root = _corpus(tmp_path, manifest, docs={
        "architecture/turn-loop.md": "# T\n" + CODE_WINS + wrapped + SOURCEMAP,
    })
    assert any("complete on ONE line" in p for p in verify_docs.verify(root))


# --- an invariant id cited in tracked Python prose (INV-DOC-009) ----------------------

def test_a_python_docstring_citing_an_undefined_id_in_a_defined_family_is_caught(
    tmp_path,
):
    """Pins INV-DOC-009. Specified by Sol, drive run 2026-08-25, cluster C7.

    Red case demonstrated: at the base commit the verifier had no
    tracked-prose pass at all and returned zero problems for this tree,
    exactly as it returned zero for the live citation of the retired
    OBS 002 id in `tests/test_pin_g5_invariants.py`.
    """
    manifest = _inv_manifest(
        "\n  invariant_tests:\n"
        "    INV-X-001: [tests/test_a.py::test_b]"
    )
    root = _corpus(tmp_path, manifest, docs=INV_DOC)

    fixture = (
        b"def test_b():\n"
        b'    """INV-X-001 replaces INV-X-002; INV-X-002 and '
        b'INV-GHOST-009 remain fixture prose."""\n'
        b"    pass\n"
    )
    (root / "tests" / "test_a.py").write_bytes(fixture)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)

    problems = verify_docs.verify(root)
    expected = (
        "tests/test_a.py:2: INV-X-002 is not defined; "
        "family X defines INV-X-001"
    )
    assert problems.count(expected) == 1
    assert len(problems) == 1


def _code(root: Path, files: dict[str, bytes]) -> list[str]:
    """Add tracked files to a miniature corpus and verify it.

    The corpus defines INV-X-001, so family X is defined INSIDE this fixture and
    undefined in the repository that holds these literals — which is why the same
    tokens are checked there and inert here.
    """
    for rel, body in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return verify_docs.verify(root)


def _prose_corpus(tmp_path: Path) -> Path:
    manifest = _inv_manifest(
        "\n  invariant_tests:\n    INV-X-001: [tests/test_a.py::test_b]"
    )
    return _corpus(tmp_path, manifest, docs=INV_DOC)


def test_an_undefined_id_in_a_python_comment_is_caught(tmp_path):
    problems = _code(_prose_corpus(tmp_path), {"casa/b.py": b"# INV-X-999\nx = 1\n"})
    assert problems == ["casa/b.py:1: INV-X-999 is not defined; family X defines INV-X-001"]


def test_a_defined_id_in_a_python_comment_passes(tmp_path):
    assert _code(_prose_corpus(tmp_path), {"casa/b.py": b"# INV-X-001 holds\n"}) == []


def test_an_ordinary_literal_is_not_prose_even_beside_a_comment(tmp_path):
    """The comment TOKEN is scanned, not the physical line. Reviewers reproduced that a
    whole-line scan turns an unrelated trailing comment into a refusal of fixture data."""
    files = {"casa/b.py": b'payload = "INV-X-999"  # fixture value\n'}
    assert _code(_prose_corpus(tmp_path), files) == []


def test_a_citation_deep_in_a_docstring_reports_its_own_physical_line(tmp_path):
    body = b'def f():\n    """one\n    two\n    INV-X-999 here\n    """\n'
    problems = _code(_prose_corpus(tmp_path), {"casa/b.py": body})
    assert problems == ["casa/b.py:4: INV-X-999 is not defined; family X defines INV-X-001"]


def test_two_ids_on_one_line_are_two_problems_and_a_repeat_is_one(tmp_path):
    body = b'# INV-X-999 INV-X-998 INV-X-999\n'
    problems = _code(_prose_corpus(tmp_path), {"casa/b.py": body})
    assert problems == [
        "casa/b.py:1: INV-X-998 is not defined; family X defines INV-X-001",
        "casa/b.py:1: INV-X-999 is not defined; family X defines INV-X-001",
    ]


def test_an_attribute_docstring_is_prose_at_module_class_and_init_scope(tmp_path):
    body = (b'A = 1\n"""INV-X-999 module attribute."""\n\n\n'
            b'class C:\n    B: int = 2\n    """INV-X-998 class attribute."""\n\n'
            b'    def __init__(self):\n        self.d = 3\n'
            b'        """INV-X-997 init attribute."""\n')
    problems = _code(_prose_corpus(tmp_path), {"casa/b.py": body})
    assert problems == [
        "casa/b.py:2: INV-X-999 is not defined; family X defines INV-X-001",
        "casa/b.py:7: INV-X-998 is not defined; family X defines INV-X-001",
        "casa/b.py:11: INV-X-997 is not defined; family X defines INV-X-001",
    ]


def test_a_string_after_an_assignment_in_an_ordinary_function_is_not_prose(tmp_path):
    """PEP 258 places attribute docstrings at module scope, class scope and a class's
    `__init__` — nowhere else. A no-op literal in an ordinary function is data, and
    refusing it would fail a correct tree."""
    body = (b'def work():\n    payload = 1\n    "INV-X-999"\n\n'
            b'def __init__(self):\n    x = 1\n    "INV-X-998"\n')
    assert _code(_prose_corpus(tmp_path), {"casa/b.py": body}) == []


def test_a_bare_string_that_is_not_a_docstring_is_not_prose(tmp_path):
    body = (b'def f(flag):\n    if flag:\n        "INV-X-999"\n\n'
            b'def g():\n    work()\n    "INV-X-998"\n\n'
            b'def h():\n    work()\n    "fixture"\n    "INV-X-997"\n')
    assert _code(_prose_corpus(tmp_path), {"casa/b.py": body}) == []


def test_a_second_docstring_after_the_first_is_prose(tmp_path):
    body = b'"""primary."""\n"""INV-X-999 secondary."""\n'
    problems = _code(_prose_corpus(tmp_path), {"casa/b.py": body})
    assert problems == ["casa/b.py:2: INV-X-999 is not defined; family X defines INV-X-001"]


def test_an_unknown_family_is_never_checked(tmp_path):
    """The verifier's own fixtures cite INV-X-* and INV-GHOST-*; a gate that fired on
    the corpus machinery's own test data would be waved through."""
    assert _code(_prose_corpus(tmp_path), {"casa/b.py": b"# INV-GHOST-009\n"}) == []


def test_an_extensionless_python_script_is_checked_by_its_shebang(tmp_path):
    files = {"bin/casactl": b"#!/usr/bin/env python3\n# INV-X-999\n",
             "bin/other": b"#!/usr/bin/python3.11 -u\n# INV-X-998\n"}
    problems = _code(_prose_corpus(tmp_path), files)
    assert problems == [
        "bin/casactl:2: INV-X-999 is not defined; family X defines INV-X-001",
        "bin/other:2: INV-X-998 is not defined; family X defines INV-X-001",
    ]


def test_a_non_python_comment_is_a_named_residual_not_a_refusal(tmp_path):
    """DELIBERATE (#679, D33 Part 1): the surface is Python. A `#`-line rule over shell
    and YAML was refuted — the repository's own shell citations live inside heredocs,
    and YAML block scalars and fenced Markdown are data. Closing this needs per-language
    comment grammars and is filed, not smuggled in."""
    files = {"run.sh": b"# INV-X-999\n", "c.yaml": b"# INV-X-998\n"}
    assert _code(_prose_corpus(tmp_path), files) == []


def test_an_untracked_python_file_is_not_checked(tmp_path):
    root = _prose_corpus(tmp_path)
    (root / "casa" / "loose.py").write_bytes(b"# INV-X-999\n")
    assert verify_docs.verify(root) == []


def test_a_python_file_with_an_encoding_cookie_is_decoded_as_python_would(tmp_path):
    body = ("# -*- coding: latin-1 -*-\n# caf\N{LATIN SMALL LETTER E WITH ACUTE}"
            " INV-X-999\n").encode("latin-1")
    problems = _code(_prose_corpus(tmp_path), {"casa/b.py": body})
    assert problems == ["casa/b.py:2: INV-X-999 is not defined; family X defines INV-X-001"]


def test_an_uninspectable_python_file_is_a_problem_not_an_exemption(tmp_path):
    files = {"casa/b.py": b"def (:\n# INV-X-999\n", "casa/c.py": b"x = 1\n\x00\n"}
    problems = _code(_prose_corpus(tmp_path), files)
    assert len(problems) == 2
    assert all("cannot be inspected" in p for p in problems)
    assert [p.split(":")[0] for p in problems] == ["casa/b.py", "casa/c.py"]


def test_a_tracked_symlink_is_a_problem_not_a_followed_path(tmp_path):
    root = _prose_corpus(tmp_path)
    (root / "casa" / "real.py").write_bytes(b"# INV-X-001\n")
    (root / "casa" / "link.py").symlink_to("real.py")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    problems = verify_docs.verify(root)
    assert problems == ["casa/link.py: a tracked symlink is not read — its target is not "
                        "the committed blob, so prose inside it cannot be checked"]


def test_a_tracked_file_missing_from_the_worktree_is_a_problem(tmp_path):
    root = _prose_corpus(tmp_path)
    (root / "casa" / "gone.py").write_bytes(b"# INV-X-001\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    (root / "casa" / "gone.py").unlink()
    assert verify_docs.verify(root) == [
        "casa/gone.py: cannot be read (FileNotFoundError) — the corpus gate must be "
        "able to see every tracked file"
    ]


def test_an_undefined_reference_inside_docs_is_reported_once(tmp_path):
    """`_check_invariants` owns docs/; the prose pass must not report it a second time."""
    root = _corpus(tmp_path, docs={
        "architecture/turn-loop.md": "# T\n" + CODE_WINS + "See INV-GHOST-009.\n" + SOURCEMAP,
    })
    problems = verify_docs.verify(root)
    assert [p for p in problems if "INV-GHOST-009" in p] == [
        "architecture/turn-loop.md: INV-GHOST-009 is referenced but never defined"
    ]


def test_a_python_file_under_docs_is_the_allowlists_problem_only(tmp_path):
    """The reachable duplicate: a tracked `.py` under docs/ is already refused by the
    publication allowlist, and the prose pass must not report the same tree twice."""
    root = _prose_corpus(tmp_path)
    (root / "docs" / "x.py").write_bytes(b"# INV-X-999\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    problems = verify_docs.verify(root)
    assert problems == [
        "docs/x.py: extension .py is not admitted",
        "docs/x.py is tracked but not in the manifest — publication is allowlist-only",
    ]


# --- invariant → pinning-test binding -------------------------------------------------

INV_DOC = {"architecture/turn-loop.md":
           "# T\n" + CODE_WINS + "**INV-X-001**: one statement.\n" + SOURCEMAP}


def _inv_manifest(binding: str = "") -> str:
    return ENTRY.replace(
        "  related: [doctrine/publishing.md]",
        "  related: []\n  defines_invariants: [INV-X-001]" + binding,
    )


def test_an_invariant_without_a_pinning_test_binding_is_refused(tmp_path):
    root = _corpus(tmp_path, _inv_manifest(), docs=INV_DOC)
    assert any(
        "INV-X-001" in p and "no pinning test" in p for p in verify_docs.verify(root)
    )


def test_a_binding_naming_an_untracked_test_file_is_refused(tmp_path):
    manifest = _inv_manifest("\n  invariant_tests:\n    INV-X-001: [tests/test_ghost.py]")
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    assert any(
        "INV-X-001" in p and "does not track" in p for p in verify_docs.verify(root)
    )


def test_a_binding_node_absent_from_the_file_is_refused(tmp_path):
    manifest = _inv_manifest(
        "\n  invariant_tests:\n    INV-X-001: [tests/test_a.py::test_vanished]"
    )
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    assert [p for p in verify_docs.verify(root) if "test_vanished" in p] == [
        "architecture/turn-loop.md: INV-X-001 names 'tests/test_a.py::test_vanished' "
        "but 'test_vanished' does not appear in tests/test_a.py"
    ]


def test_a_correct_binding_passes(tmp_path):
    manifest = _inv_manifest("\n  invariant_tests:\n    INV-X-001: [tests/test_a.py::test_b]")
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    assert verify_docs.verify(root) == []


def test_a_module_level_async_binding_passes(tmp_path):
    """An `async def` test at module level resolves; the same coroutine moved into a
    class under the same bare binding does not, since `pytest file::test_b` then
    collects nothing (#1736)."""
    manifest = _inv_manifest("\n  invariant_tests:\n    INV-X-001: [tests/test_a.py::test_b]")
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "tests" / "test_a.py").write_text("async def test_b():\n    pass\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    assert verify_docs.verify(root) == []
    (root / "tests" / "test_a.py").write_text(
        "class TestC:\n    async def test_b(self):\n        pass\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    problems = verify_docs.verify(root)
    assert any("INV-X-001" in p and "Class::method" in p for p in problems), problems


def _bound_corpus(tmp_path, ref: str, source: str):
    manifest = _inv_manifest(f"\n  invariant_tests:\n    INV-X-001: ['{ref}']")
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "tests" / "test_a.py").write_text(source)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


def _inv_problems(root) -> list[str]:
    return [p for p in verify_docs.verify(root) if "INV-X-001" in p]


def test_a_binding_outside_the_checked_suites_is_refused(tmp_path):
    """Only the unit suites under `tests/` and `casa_browser/tests/` compare bindings with
    what pytest collected; a binding to a tracked file elsewhere would be checked by
    nobody, so the corpus refuses it (#1736)."""
    manifest = _inv_manifest(
        "\n  invariant_tests:\n    INV-X-001: [scripts/check_a.py::test_b]")
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "scripts").mkdir()
    (root / "scripts" / "check_a.py").write_text("def test_b():\n    pass\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    problems = _inv_problems(root)
    assert any("'scripts/check_a.py::test_b', outside the unit suites" in p
               for p in problems), problems


def test_a_dotted_class_method_binding_is_refused(tmp_path):
    """`TestC.test_b` is not a pytest node id (`pytest file::TestC.test_b` collects
    nothing); a dot must not be read as attribute traversal (#1736)."""
    root = _bound_corpus(tmp_path, "tests/test_a.py::TestC.test_b",
                         "class TestC:\n    def test_b(self):\n        pass\n")
    problems = _inv_problems(root)
    assert any("is not a pytest node id" in p and "Class::method" in p
               for p in problems), problems


def test_a_bare_test_class_binding_passes(tmp_path):
    """`pytest file::TestC` collects the class's tests: a class binding is valid."""
    root = _bound_corpus(tmp_path, "tests/test_a.py::TestC",
                         "class TestC:\n    def test_b(self):\n        pass\n")
    assert _inv_problems(root) == []


def test_a_plain_binding_naming_a_method_inside_a_class_is_refused(tmp_path):
    """`pytest tests/test_a.py::test_b` collects nothing when `test_b` is a method of
    `TestC` — the id that collects it is `tests/test_a.py::TestC::test_b` (#1736). The
    plain arm used to search the file's text, so the method's name satisfied it and an
    invariant bound only by such ids was unbound in effect while the corpus stayed green."""
    manifest = _inv_manifest("\n  invariant_tests:\n    INV-X-001: [tests/test_a.py::test_b]")
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "tests" / "test_a.py").write_text(
        "class TestC:\n    def test_b(self):\n        pass\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    problems = verify_docs.verify(root)
    assert any(
        "INV-X-001" in p and "'test_b' does not appear" in p and "Class::method" in p
        for p in problems
    ), problems


def test_a_plain_binding_quoted_only_in_a_comment_or_string_is_refused(tmp_path):
    """A comment or a string literal that names the test is not the test (#1736)."""
    manifest = _inv_manifest("\n  invariant_tests:\n    INV-X-001: [tests/test_a.py::test_b]")
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "tests" / "test_a.py").write_text(
        "# test_b was folded into test_c\n"
        "NOTE = 'see test_b'\n\n\n"
        "def test_c():\n    pass\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    problems = verify_docs.verify(root)
    assert any("INV-X-001" in p and "'test_b' does not appear" in p for p in problems), (
        problems
    )


def test_a_class_qualified_binding_resolves_via_ast(tmp_path):
    """A pytest-runnable `Class::method` node id (a test nested inside a
    class, e.g. `pytest tests/test_a.py::TestC::test_b`) must verify —
    Python source never contains a literal '::' between a class and its
    method, so it resolves structurally via AST, exactly like a `covers:`
    entry's dotted symbol."""
    manifest = _inv_manifest(
        "\n  invariant_tests:\n    INV-X-001: [tests/test_a.py::TestC::test_b]"
    )
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "tests" / "test_a.py").write_text(
        "def test_b():\n    pass\n\n\nclass TestC:\n    def test_b(self):\n        pass\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    assert verify_docs.verify(root) == []


def test_a_class_qualified_binding_naming_a_missing_method_is_refused(tmp_path):
    manifest = _inv_manifest(
        "\n  invariant_tests:\n    INV-X-001: [tests/test_a.py::TestC::test_gone]"
    )
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "tests" / "test_a.py").write_text(
        "def test_b():\n    pass\n\n\nclass TestC:\n    def test_b(self):\n        pass\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    assert any(
        "TestC::test_gone" in p and "does not resolve" in p
        for p in verify_docs.verify(root)
    )


def test_a_parametrised_binding_is_refused_naming_the_unparametrised_id(tmp_path):
    """The binding is the UNPARAMETRISED node id (#812): `test_b[False]` names no Python
    identifier, so it can never resolve, and inside a flow-style list the brackets do not
    even parse. The refusal says so, for the module-level and the class-qualified shape
    both, and fires before either resolution arm reads the file."""
    manifest = _inv_manifest(
        "\n  invariant_tests:\n    INV-X-001: ['tests/test_a.py::test_b[False]', "
        "'tests/test_a.py::TestC::test_b[False]']"
    )
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "tests" / "test_a.py").write_text(
        "def test_b():\n    pass\n\n\nclass TestC:\n    def test_b(self):\n        pass\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    problems = verify_docs.verify(root)
    hinted = [p for p in problems if "bound by its unparametrised node id" in p]
    assert len(hinted) == 2
    assert any("test_b[False]' does not resolve in tests/test_a.py" in p for p in hinted)
    assert any("TestC::test_b[False]' does not resolve in tests/test_a.py" in p for p in hinted)


def test_a_parametrised_binding_is_refused_even_when_a_comment_quotes_it(tmp_path):
    """A bracketed node id is refused BEFORE either resolution arm looks at the file.
    The module-level arm was then a substring search, so a comment (or a docstring, or
    a string literal) that happens to quote `test_b[False]` used to satisfy it and the
    corpus went green on a binding pytest would never collect. Red at the tree that
    only added the hint: `verify()` returned `[]` for this corpus."""
    manifest = _inv_manifest(
        "\n  invariant_tests:\n    INV-X-001: ['tests/test_a.py::test_b[False]']"
    )
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    (root / "tests" / "test_a.py").write_text(
        "def test_b():\n    pass\n\n\n# the False case of test_b[False] is the one that bites\n"
    )
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    problems = verify_docs.verify(root)
    refused = [
        p for p in problems
        if "INV-X-001" in p and "tests/test_a.py::test_b[False]" in p
        and "bound by its unparametrised node id" in p
    ]
    assert refused, problems


def test_the_pinning_sentinel_is_a_failure_naming_the_invariant(tmp_path):
    """The sentinel makes the missing-test backlog mechanical: the corpus is RED until
    every sentinel is replaced by a real, demonstrated-red pinning test."""
    manifest = _inv_manifest(
        "\n  invariant_tests:\n    INV-X-001: [tests/PINNING-TEST-MISSING]"
    )
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    assert any(
        "INV-X-001" in p and "PINNING-TEST-MISSING" in p for p in verify_docs.verify(root)
    )


def test_a_binding_for_an_undeclared_invariant_is_refused(tmp_path):
    """Bidirectional, like every other manifest check: a binding surviving its invariant's
    removal would keep a dead test looking load-bearing."""
    manifest = _inv_manifest(
        "\n  invariant_tests:\n"
        "    INV-X-001: [tests/test_a.py::test_b]\n"
        "    INV-X-009: [tests/test_a.py::test_b]"
    )
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    assert any(
        "INV-X-009" in p and "does not declare" in p for p in verify_docs.verify(root)
    )


def test_a_malformed_invariant_tests_field_is_a_finding_not_a_traceback(tmp_path):
    manifest = _inv_manifest("\n  invariant_tests: [not, a, mapping]")
    root = _corpus(tmp_path, manifest, docs=INV_DOC)
    assert any("invariant_tests" in p and "mapping" in p for p in verify_docs.verify(root))


# --- only a document may declare an invariant (#705) ----------------------------------

def _kind_flip(manifest: str, kind: str) -> str:
    """Give the declaring entry a non-document `kind`, changing nothing else."""
    return manifest.replace(
        "- doc: architecture/turn-loop.md",
        f"- doc: architecture/turn-loop.md\n  kind: {kind}",
    )


def _refusal(doc: str, kind: str) -> str:
    return (
        f"{doc}: kind {kind!r} may not carry non-empty `defines_invariants` or "
        f"`invariant_tests` — only a document is rendered into the generated invariant "
        f"index, so an invariant declared here would count as defined for every corpus "
        f"check and appear in no index at all"
    )


@pytest.mark.parametrize("kind", ["index", "generated", "meta"])
@pytest.mark.parametrize("shape", ["declaration", "binding"])
def test_invariant_metadata_on_a_non_document_entry_is_refused(tmp_path, kind, shape):
    """A declaration on a non-document entry escaped BOTH the binding check and the
    index (#705): `verify()` gated the anchors-no-source check and the whole four-arm
    `_check_invariant_tests` on `kind in DOCUMENT_KINDS`, while `_invariant_rows` renders
    from `_documents()` only. All three non-document kinds escaped, and so did a binding
    carried without a declaration, so each is its own arm — a single arm would leave the
    others unpinned.

    The count assertions are exact on purpose: widening `_check_invariant_tests` to every
    kind would produce a *different* finding for the declaration arms and none at all for
    the binding arms, and must not pass this."""
    if shape == "declaration":
        manifest, docs, also = _inv_manifest(), INV_DOC, []
    else:
        # `DOC`, not `INV_DOC`: a document defining INV-X-001 that the entry does not
        # declare draws the base's own declared-vs-actual finding, which would satisfy a
        # loose assertion for a reason that has nothing to do with this rule. With `DOC`
        # nothing defines INV-X-001, so the base's reference-resolution check fires
        # instead — measured, not predicted, and asserted by name below rather than
        # tolerated by an inexact count.
        manifest = ENTRY + "  invariant_tests:\n    INV-X-001: [tests/test_a.py::test_b]\n"
        docs = DOC
        also = ["manifest.yaml: INV-X-001 is referenced but never defined"]

    root = _corpus(tmp_path, _kind_flip(manifest, kind), docs=docs)
    problems = verify_docs.verify(root)
    expected = _refusal("architecture/turn-loop.md", kind)
    assert problems.count(expected) == 1, problems
    assert sorted(problems) == sorted([expected] + also), problems


@pytest.mark.parametrize("kind", ["index", "generated", "meta"])
def test_a_non_document_entry_carrying_no_invariant_metadata_is_untouched(tmp_path, kind):
    """The rule fires on the metadata, not on the kind: the twelve real non-document
    entries carry none of it and must stay clean."""
    root = _corpus(tmp_path, _kind_flip(ENTRY, kind), docs=DOC)
    assert verify_docs.verify(root) == []


def test_an_unknown_kind_declaring_an_invariant_keeps_the_document_treatment(tmp_path):
    """An unknown kind is reported and COERCED to `document` before any kind-conditional
    check runs, so it is not in the escaping class and must not be diverted into the
    non-document refusal — it still owes a pinning test."""
    root = _corpus(tmp_path, _kind_flip(_inv_manifest(), "spreadsheet"), docs=INV_DOC)
    problems = verify_docs.verify(root)
    assert any("unknown kind 'spreadsheet'" in p for p in problems), problems
    assert any(
        "INV-X-001" in p and "no pinning test" in p for p in problems
    ), problems
    assert not any("may not carry non-empty" in p for p in problems), problems


# --- generated navigation ------------------------------------------------------------

def test_llms_links_resolve_relative_to_the_docs_directory(tmp_path):
    """Emitting `docs/...` from inside docs/ would resolve to docs/docs/..."""
    import re as _re
    root = _corpus(tmp_path)
    out = verify_docs.render_llms(root)
    targets = _re.findall(r"\]\(([^)]+)\)", out)
    assert targets
    for target in targets:
        assert not target.startswith("docs/")
        assert (root / "docs" / target).exists()


def test_llms_row_names_the_document_under_its_section_and_links_the_full_path(tmp_path):
    """The directory is in the section heading and in the target, not repeated in the
    link text of every row."""
    out = verify_docs.render_llms(_corpus(tmp_path))
    assert "## Architecture" in out
    assert "- [turn-loop.md](architecture/turn-loop.md): " in out
    assert "[architecture/turn-loop.md]" not in out


def test_routing_is_keyed_on_the_task_and_omits_indexes(tmp_path):
    out = verify_docs.render_routing(_corpus(tmp_path))
    assert "the turn lifecycle or turn timeouts" in out
    assert "llms.txt" not in out


def test_stale_nav_writes_nothing(tmp_path):
    root = _corpus(tmp_path)
    before = {p: p.read_bytes() for p in (root / "docs").rglob("*") if p.is_file()}
    assert verify_docs.stale_nav(root), "the seeded corpus is stale"
    after = {p: p.read_bytes() for p in (root / "docs").rglob("*") if p.is_file()}
    assert before == after, "--check-nav must not mutate what it inspects"


def test_write_nav_is_idempotent_and_keeps_handwritten_text(tmp_path):
    root = _corpus(tmp_path)
    readme = root / "docs" / "README.md"
    readme.write_text("# Docs\n\nRead me first.\n\n<!-- BEGIN ROUTING -->\nstale\n<!-- END ROUTING -->\n\nFooter.\n")
    verify_docs.write_nav(root)
    assert verify_docs.write_nav(root) == []
    assert verify_docs.stale_nav(root) == []
    text = readme.read_text()
    assert "Read me first." in text and "Footer." in text and "stale" not in text


def test_the_sourcemap_is_injected_from_the_manifest(tmp_path):
    root = _corpus(tmp_path)
    verify_docs.write_nav(root)
    text = (root / "docs" / "architecture" / "turn-loop.md").read_text()
    assert "casa/a.py::A.b" in text
    assert "tests/test_a.py::test_b" in text


# --- docs impact ---------------------------------------------------------------------

def test_impacted_docs_maps_a_changed_path_to_its_claimants(tmp_path):
    root = _corpus(tmp_path)
    assert verify_docs.impacted_docs(root, ["casa/a.py"]) == {"architecture/turn-loop.md"}
    assert verify_docs.impacted_docs(root, ["casa/unclaimed.py"]) == set()


def test_impacted_docs_honours_a_claim_deleted_in_the_same_change(tmp_path):
    """Dropping the covers anchor in the same PR must not drop the obligation."""
    root = _corpus(tmp_path, ENTRY.replace("  covers: [casa/a.py::A.b]\n", ""))
    assert verify_docs.impacted_docs(root, ["casa/a.py"]) == set()
    assert verify_docs.impacted_docs(root, ["casa/a.py"], base_manifest=ENTRY) == {
        "architecture/turn-loop.md"
    }


# --- round-9 findings ----------------------------------------------------------------

def test_an_anchor_through_a_tracked_symlink_is_rejected(tmp_path):
    """The lexical path is tracked, so the tracked-set check passes — and then symbol
    resolution reads the destination, which may not be in the commit at all."""
    root = _corpus(tmp_path, ENTRY.replace("casa/a.py::A.b", "casa/link.py::A.b"))
    (root / "casa" / "hidden.py").write_text("class A:\n    def b(self):\n        pass\n")
    (root / "casa" / "link.py").symlink_to("hidden.py")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    assert any("is a symlink" in p for p in verify_docs.verify(root))


def test_an_invariant_with_no_statement_is_caught(tmp_path):
    """It renders as a blank row; only the terminal-punctuation heuristic was checked."""
    manifest = ENTRY.replace("  related: [doctrine/publishing.md]",
                             "  related: []\n  defines_invariants: [INV-X-001]")
    root = _corpus(tmp_path, manifest, docs={
        "architecture/turn-loop.md": "# T\n" + CODE_WINS + "**INV-X-001**:\n" + SOURCEMAP,
    })
    assert any("no statement on its definition line" in p for p in verify_docs.verify(root))


def test_a_root_level_document_is_rejected(tmp_path):
    """It verifies cleanly but render_llms emits only the three configured prefixes, so it
    would be absent from the flat index it is supposed to appear in."""
    manifest = ENTRY + "\n- doc: stray.md\n  summary: s\n  when_changing: w\n"
    root = _corpus(tmp_path, manifest,
                   docs={**DOC, "stray.md": "# Stray\n" + CODE_WINS + SOURCEMAP})
    assert any("root-level document is omitted" in p for p in verify_docs.verify(root))


def test_reversed_routing_markers_are_reported_not_raised(tmp_path):
    root = _corpus(tmp_path)
    (root / "docs" / "README.md").write_text(
        "# Docs\n\n<!-- END ROUTING -->\n<!-- BEGIN ROUTING -->\n"
    )
    try:
        verify_docs.nav_targets(root)
    except SystemExit as exc:
        assert "reversed" in str(exc)
    else:
        raise AssertionError("reversed markers should be reported")


# --- prose must not name code that does not exist ---------------------------------------
#
# These exist because the check was added AFTER the failure it prevents had already been
# committed: a published sentence named `Agent._attempt_bypass_turn`, which is a closure
# nested inside `Agent._process` and not an attribute of Agent at all. The claim survived
# symbol-anchor verification, because the anchors were right and only the prose was wrong.

MODULES = {"agent.py", "agent_registry.py"}
NAMES = {
    "Agent",
    "Agent._process",              # a real method
    "_process",
    "_attempt_bypass_turn",        # a closure: defined, but not a method of anything
    "AgentRegistry",
    "AgentRegistry.tier_for_role",
    "tier_for_role",
    "build",                       # a method of some other class, i.e. inheritable
    "Base.build",
}


def _prose(text):
    return verify_docs._check_prose_code(text, "d.md", MODULES, NAMES)


def test_a_closure_named_as_a_method_is_refused():
    """The exact sentence that shipped wrong."""
    problems = _prose("see `Agent._attempt_bypass_turn` for the bypass")
    assert problems, "a closure dressed up as a method must not pass"
    assert "not a method of any class" in problems[0]


def test_a_real_method_passes():
    assert not _prose("`Agent._process` drives the turn")


def test_an_inherited_method_passes():
    """Only definition sites are recorded, so a subclass reference must not be refused."""
    assert not _prose("`AgentRegistry.build` assembles the index")


def test_a_retired_module_is_refused():
    problems = _prose("configured in `marketplace_ops.py`")
    assert problems and "does not exist" in problems[0]


def test_a_live_module_passes():
    assert not _prose("configured in `agent_registry.py`")


def test_an_invented_function_is_refused():
    problems = _prose("call `totally_made_up_thing()` first")
    assert problems and "does not exist" in problems[0]


def test_a_method_of_a_nested_class_is_not_flagged_as_a_closure():
    """`ast.walk` collects nested classes; if it did not, honest prose would be refused."""
    import ast as _ast
    tree = _ast.parse("class Outer:\n    class Inner:\n        def go(self): pass\n")
    found = set()
    for node in _ast.walk(tree):
        if isinstance(node, _ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                    found.add(f"{node.name}.{sub.name}")
    assert "Inner.go" in found


def test_a_reference_document_is_admitted(tmp_path):
    """reference/ is a corpus directory (operator reference docs); it renders
    into its own llms.txt section and passes the top-dir check."""
    manifest = ENTRY.replace("architecture/turn-loop.md", "reference/ops.md")
    root = _corpus(tmp_path, manifest, docs={"reference/ops.md": "# O\n" + CODE_WINS + SOURCEMAP})
    assert verify_docs.verify(root) == []
    assert "reference/ops.md" in verify_docs.render_llms(root)


def test_default_invocation_fails_on_stale_nav(tmp_path, monkeypatch, capsys):
    """The documented keep-me-green command is the BARE invocation; it must
    fail on stale generated navigation exactly like the gate does (which
    passes --check-nav). Pre-fix, the bare run printed a green corpus verdict
    over a stale routing table and the mismatch surfaced only at push time.

    Red case demonstrated: restoring the `if "--check-nav" in args:` guard
    around the staleness check fails this test.
    """
    root = _corpus(tmp_path)
    assert verify_docs.stale_nav(root), "the seeded corpus must start stale"
    monkeypatch.setattr(sys, "argv", ["verify_docs", str(root)])
    assert verify_docs.main() == 1
    out = capsys.readouterr().out
    assert "generated navigation is stale" in out


# --- manifest shards (#367) ----------------------------------------------------------

SHARD_META = """
- doc: manifest.d/architecture.yaml
  kind: meta
  summary: Manifest shard - architecture documents.
"""


def _sharded_corpus(tmp_path: Path, shard_body: str) -> Path:
    root = _corpus(tmp_path, manifest=SHARD_META, stage=False)
    shard_dir = tmp_path / "docs" / "manifest.d"
    shard_dir.mkdir()
    (shard_dir / "architecture.yaml").write_text(shard_body)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return root


def test_a_shard_under_manifest_d_contributes_entries(tmp_path):
    """#367: the manifest shards at its ceiling — entries in docs/manifest.d/*.yaml
    are loaded exactly like root entries, so a corpus whose documents are claimed
    only by a shard verifies clean."""
    root = _sharded_corpus(tmp_path, ENTRY)
    assert verify_docs.verify(root) == []


def test_a_dead_anchor_in_a_shard_is_caught(tmp_path):
    """Shard entries are VERIFIED, not merely admitted — a dead anchor in a
    shard must bite exactly as it does in the root manifest."""
    root = _sharded_corpus(tmp_path, ENTRY.replace("casa/a.py::A.b", "casa/a.py::A.zzz"))
    assert any("A.zzz" in p for p in verify_docs.verify(root))


def test_a_shard_over_the_index_ceiling_in_tree_mode_is_a_notice(tmp_path):
    """Index kinds follow the same trigger rule as documents: without a base
    there is nothing to measure a crossing against, so tree mode reports."""
    root = _sharded_corpus(tmp_path, ENTRY + ("# pad\n" * 7000))
    problems, notices = verify_docs.check_ceilings(root)
    assert problems == []
    assert any("architecture.yaml" in n and "40 KB index ceiling" in n for n in notices)
    assert not any("40 KB" in p for p in verify_docs.verify(root))


def test_a_document_may_not_live_under_manifest_d(tmp_path):
    """manifest.d/ holds manifest shards only — a kind:document entry whose file
    hides there escapes the routing/index rules and is refused."""
    rogue = (
        "- doc: manifest.d/rogue.md\n"
        "  summary: Sneaky.\n"
        "  when_changing: nothing\n"
    )
    root = _corpus(
        tmp_path, manifest=rogue,
        docs={"manifest.d/rogue.md": "# Rogue\n" + CODE_WINS + SOURCEMAP},
    )
    assert any("manifest.d" in p and "rogue.md" in p for p in verify_docs.verify(root))


def test_a_doc_duplicated_between_root_and_shard_is_caught(tmp_path):
    root = _corpus(tmp_path, manifest=SHARD_META + ENTRY, stage=False)
    shard_dir = tmp_path / "docs" / "manifest.d"
    shard_dir.mkdir()
    (shard_dir / "architecture.yaml").write_text(ENTRY)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    assert any("listed twice" in p for p in verify_docs.verify(root))


# --- the invariant index shards by family letter (#843) ---------------------------

INV_SHARD_ENTRY = """
- doc: architecture/turn-loop.md
  summary: How one inbound message becomes one agent turn.
  when_changing: the turn lifecycle or turn timeouts
  covers: [casa/a.py::A.b]
  tests: [tests/test_a.py::test_b]
  related: [doctrine/publishing.md]
  defines_invariants: [INV-BZ-001, INV-C-001, INV-DZ-001, INV-E-001, INV-EVAL-001, INV-F-001, INV-JZ-001,
                       INV-K-001, INV-MEM-001,
                       INV-N-001, INV-OBS-001, INV-PKZ-001, INV-PL-001, INV-PQZ-001,
                       INV-PR-001, INV-PUB-001,
                       INV-R-001, INV-RZ-001, INV-S-001, INV-VOICE-001]
  invariant_tests:
    INV-BZ-001: [tests/test_a.py::test_b]
    INV-C-001: [tests/test_a.py::test_b]
    INV-DZ-001: [tests/test_a.py::test_b]
    INV-E-001: [tests/test_a.py::test_b]
    INV-EVAL-001: [tests/test_a.py::test_b]
    INV-F-001: [tests/test_a.py::test_b]
    INV-JZ-001: [tests/test_a.py::test_b]
    INV-K-001: [tests/test_a.py::test_b]
    INV-MEM-001: [tests/test_a.py::test_b]
    INV-N-001: [tests/test_a.py::test_b]
    INV-OBS-001: [tests/test_a.py::test_b]
    INV-PKZ-001: [tests/test_a.py::test_b]
    INV-PL-001: [tests/test_a.py::test_b]
    INV-PQZ-001: [tests/test_a.py::test_b]
    INV-PR-001: [tests/test_a.py::test_b]
    INV-PUB-001: [tests/test_a.py::test_b]
    INV-R-001: [tests/test_a.py::test_b]
    INV-RZ-001: [tests/test_a.py::test_b]
    INV-S-001: [tests/test_a.py::test_b]
    INV-SZ-001: [tests/test_a.py::test_b]
    INV-T-001: [tests/test_a.py::test_b]
    INV-VOICE-001: [tests/test_a.py::test_b]
"""

INV_SHARD_DOC = {
    "architecture/turn-loop.md": (
        "# Turn loop\n" + CODE_WINS + "\n\n"
        "**INV-BZ-001**: last family of the first shard, just below its bound.\n\n"
        "**INV-C-001**: first family of the second shard, exactly at the bound.\n\n"
        "**INV-DZ-001**: last family of the second shard, just below its bound.\n\n"
        "**INV-E-001**: first family of the third shard, exactly at the bound.\n\n"
        "**INV-EVAL-001**: last family of the third shard.\n\n"
        "**INV-F-001**: first family of the fourth shard.\n\n"
        "**INV-JZ-001**: last family of the fourth shard, just below its bound.\n\n"
        "**INV-K-001**: first family of the fifth shard, exactly at the bound.\n\n"
        "**INV-MEM-001**: last family of the fifth shard.\n\n"
        "**INV-N-001**: first family of the sixth shard.\n\n"
        "**INV-OBS-001**: an ordinary family of the sixth shard.\n\n"
        "**INV-PKZ-001**: last family of the sixth shard, just below its bound.\n\n"
        "**INV-PL-001**: first family of the seventh shard, exactly at the bound.\n\n"
        "**INV-PQZ-001**: last family of the seventh shard, just below its bound.\n\n"
        "**INV-PR-001**: first family of the eighth shard, exactly at the bound.\n\n"
        "**INV-PUB-001**: an ordinary family of the eighth shard.\n\n"
        "**INV-R-001**: the eighth shard owns the whole range up to its bound.\n\n"
        "**INV-RZ-001**: last family of the eighth shard, just below the bound.\n\n"
        "**INV-S-001**: first family of the ninth shard.\n\n"
        "**INV-SZ-001**: last family of the ninth shard, just below its bound.\n\n"
        "**INV-T-001**: first family of the tenth shard, exactly at the bound.\n\n"
        "**INV-VOICE-001**: an ordinary family of the tenth shard.\n"
        + SOURCEMAP
    )
}


# Literal on purpose: derived from `_INV_SHARDS`, these would describe whatever table
# the code happens to hold, and a dropped or renamed shard row would simply stop being
# checked. The pins below compare the RENDERED layout against this fixed expectation.
INV_SHARD_PATHS = (
    "doctrine/invariants.md",
    "doctrine/invariants-c-d.md",
    "doctrine/invariants-e.md",
    "doctrine/invariants-f-j.md",
    "doctrine/invariants-k-m.md",
    "doctrine/invariants-n-pk.md",
    "doctrine/invariants-pl-pq.md",
    "doctrine/invariants-pr-r.md",
    "doctrine/invariants-s.md",
    "doctrine/invariants-t-z.md",
)
INV_SHARD_LABELS = ("A-B", "C-D", "E", "F-J", "K-M", "N-PK", "PL-PQ", "PR-R", "S", "T-Z")


def _shard_rows(root: Path) -> dict[str, list[str]]:
    """Every rendered invariant-index shard, keyed by the path actually rendered —
    NOT by the paths the table names, so a missing or extra shard shows up as a
    layout difference rather than a KeyError."""
    targets = verify_docs.nav_targets(root)
    return {
        path: [line.split("`")[1] for line in body.splitlines()
               if line.startswith("| `INV-")]
        for path, body in targets.items()
        if path.startswith("doctrine/invariants")
    }


def test_every_family_lands_in_exactly_one_shard_at_the_c_e_f_k_n_pl_pr_s_and_t_boundaries(tmp_path):
    """#843, then #953, then #1218, then #998, then #1275, then PL-R, then the A-D split,
    then the F-M split (#1697): each shard outgrew the index ceiling in turn and the
    index now shards TEN ways. A family sorting exactly AT a boundary (`C`, `E`, `F`,
    `K`, `N`, `PL`, `PR`, `S`, `T`) opens the later shard, one sorting just below it
    (`BZ`, `DZ`, `EVAL`, `JZ`, `MEM`, `PKZ`, `PQZ`, `RZ`, `SZ`) closes the earlier one,
    and every row appears exactly once across the ten — so a boundary compared with
    the wrong inequality, a bound moved off `C`
    to anywhere in `BZ`..`C` or up to `DZ`, a bound moved off `E` to anywhere in
    `DZ`..`E` or up to `EVAL`, a bound moved off `K` to anywhere in `JZ`..`K` or up
    to `MEM`, a bound moved off `PL` to anywhere in `PKZ`..`PL` or
    up to `PQZ`, a bound moved off `PR` to anywhere in `PQZ`..`PR` or up to `PUB`, a
    bound moved off `S` to anywhere in `R`..`RZ` or up to `SZ`, a
    bound moved off `T` to anywhere in `S`..`SZ` or up to `VOICE`, a shard table
    left at nine rows, or a family the table assigns nowhere is caught here. The
    expected layout is literal test data, never read back from `_INV_SHARDS`."""
    root = _corpus(tmp_path, manifest=INV_SHARD_ENTRY, docs=INV_SHARD_DOC)
    rows = _shard_rows(root)
    assert rows == {
        "doctrine/invariants.md": ["INV-BZ-001"],
        "doctrine/invariants-c-d.md": ["INV-C-001", "INV-DZ-001"],
        "doctrine/invariants-e.md": ["INV-E-001", "INV-EVAL-001"],
        "doctrine/invariants-f-j.md": ["INV-F-001", "INV-JZ-001"],
        "doctrine/invariants-k-m.md": ["INV-K-001", "INV-MEM-001"],
        "doctrine/invariants-n-pk.md": ["INV-N-001", "INV-OBS-001", "INV-PKZ-001"],
        "doctrine/invariants-pl-pq.md": ["INV-PL-001", "INV-PQZ-001"],
        "doctrine/invariants-pr-r.md": ["INV-PR-001", "INV-PUB-001", "INV-R-001",
                                        "INV-RZ-001"],
        "doctrine/invariants-s.md": ["INV-S-001", "INV-SZ-001"],
        "doctrine/invariants-t-z.md": ["INV-T-001", "INV-VOICE-001"],
    }
    assert sorted(sum(rows.values(), [])) == [
        "INV-BZ-001", "INV-C-001", "INV-DZ-001", "INV-E-001", "INV-EVAL-001", "INV-F-001", "INV-JZ-001",
        "INV-K-001", "INV-MEM-001", "INV-N-001", "INV-OBS-001",
        "INV-PKZ-001", "INV-PL-001", "INV-PQZ-001", "INV-PR-001", "INV-PUB-001", "INV-R-001", "INV-RZ-001",
        "INV-S-001", "INV-SZ-001", "INV-T-001", "INV-VOICE-001"]
    assert len(sum(rows.values(), [])) == 22


def test_each_shard_names_every_other_shard_and_its_own_range(tmp_path):
    """A reader landing on any shard can reach the other nine in one hop, the
    title states the range the shard OWNS, and no shard links to itself. Counted
    across the ten: ninety sibling links, zero self-links."""
    root = _corpus(tmp_path, manifest=INV_SHARD_ENTRY, docs=INV_SHARD_DOC)
    targets = verify_docs.nav_targets(root)
    rendered = sorted(p for p in targets if p.startswith("doctrine/invariants"))
    assert rendered == sorted(INV_SHARD_PATHS)

    siblings = 0
    for path, label in zip(INV_SHARD_PATHS, INV_SHARD_LABELS):
        body = targets[path]
        assert body.startswith(f"# Invariants ({label})\n")
        see_also = [ln for ln in body.splitlines() if "see also" in ln]
        assert len(see_also) == 1
        for other in INV_SHARD_PATHS:
            href = Path(other).name
            want = 0 if other == path else 1
            assert see_also[0].count(f"[`{other}`]({href})") == want
            siblings += see_also[0].count(f"[`{other}`]({href})")
    assert siblings == 90


# One literal lead per family on each side of each real bound pinned below, quoted
# from the committed payload: independent of the renderer and of the manifest.
SPLIT_LEADS = {
    "doctrine/invariants-s.md": [
        "| `INV-SPEC-001` | No durable component-store write happens",
        "| `INV-STATE-001` | Only an explicit whitelist of the mapped configuration root",
        "| `INV-SYS-001` | Config materialisation depends on config validation",
    ],
    "doctrine/invariants-t-z.md": [
        "| `INV-TG-001` | A webhook update is accepted only when a secret is configured",
        "| `INV-TOOL-001` | The result wrapper marks an outer error only",
        "| `INV-TRIG-001` | A resident's scheduled trigger registers only",
        "| `INV-TURN-001` | The resume-versus-fresh decision is re-derived",
        "| `INV-VOICE-001` | Every voice route refuses a request",
    ],
}

AB_CD_SPLIT_LEADS = {
    "doctrine/invariants.md": [
        "| `INV-AGENT-001` | A role claimed by both a resident and a specialist is refused",
        "| `INV-BRW-001` | Root bootstrap removes the Supervisor token",
    ],
    "doctrine/invariants-c-d.md": [
        "| `INV-CB-001` | The callback route serves only names present in the consented overlay",
        "| `INV-CFG-001` | Exactly seven reload scopes exist",
        "| `INV-CONC-001` | The bus dequeues per role in priority order",
        "| `INV-DESK-004` | A Telegram DM text message that replies to another message",
        "| `INV-DOC-001` | Every document repeats the code-wins line verbatim",
    ],
}

FJ_KM_SPLIT_LEADS = {
    "doctrine/invariants-f-j.md": [
        "| `INV-FILE-002` | A role's hooks carry the inbound-file read grant",
        "| `INV-GUEST-001` | A summons of an agent's own bot from anyone but the operator",
        "| `INV-JOB-001` | Every job mutation writes the complete snapshot to disk",
    ],
    "doctrine/invariants-k-m.md": [
        "| `INV-MCP-002` | The internal endpoint is reachable only from inside the container",
        "| `INV-MEM-003` | An unrecognised channel reads at the least-sensitive tier.",
    ],
}


def _assert_real_split(low: str, mid: str, high: str | None, kept_shard: str,
                       moved_shard: str, leads: dict[str, list[str]]) -> set[str]:
    """Read from the COMMITTED corpus, not a fixture. The expected rows come from the
    DECLARING documents (each `**INV-…**:` line of a manifest document), never from
    the index being checked, so a row dropped from the index is missing, not
    unexpected. Families in `low`..`mid` (exclusive) are kept, families in
    `mid`..`high` (exclusive; unbounded when `high` is None) are moved.

    (a) Partition, resolved through the manifest's generated index entries: the
    shards holding the kept families and the shards holding the moved families are
    disjoint, and they are exactly `kept_shard` and `moved_shard`.
    (b) Payload: every declared kept and moved row — `| id | statement | home |`,
    with the statement as its document declares it — occurs exactly ONCE across
    every markdown file under docs/, in its shard, and each literal lead in
    `leads` sits on exactly one line corpus-wide, in its named shard.

    Returns the manifest's generated invariant-index paths."""
    docs = REPO_ROOT / "docs"
    entries = []
    for source in [docs / "manifest.yaml"] + sorted((docs / "manifest.d").glob("*.yaml")):
        entries.extend(yaml.safe_load(source.read_text()) or [])
    index = sorted(e["doc"] for e in entries
                   if e.get("kind") == "generated" and e["doc"].startswith("doctrine/invariants"))

    declared: dict[str, str] = {}
    for entry in entries:
        if entry.get("kind", "document") != "document":
            continue
        for line in (docs / entry["doc"]).read_text().splitlines():
            match = re.search(r"\*\*(INV-[A-Z]+-\d+)\*\*\s*:", line)
            if match:
                inv, statement = match.group(1), line.split(":", 1)[1].strip()
                declared[inv] = f"| `{inv}` | {statement} | [`{entry['doc']}`](../{entry['doc']}) |"
    family = lambda inv: inv.split("-")[1]  # noqa: E731
    kept = sorted(i for i in declared if low <= family(i) < mid)
    moved = sorted(i for i in declared
                   if family(i) >= mid and (high is None or family(i) < high))
    assert kept and moved

    holders: dict[str, list[str]] = {}
    for shard in index:
        for line in (docs / shard).read_text().splitlines():
            if line.startswith("| `INV-"):
                holders.setdefault(line.split("`")[1], []).append(shard)
    kept_shards = {s for i in kept for s in holders.get(i, [])}
    moved_shards = {s for i in moved for s in holders.get(i, [])}
    assert kept_shards.isdisjoint(moved_shards), (kept_shards, moved_shards)
    assert {kept_shard, moved_shard} <= set(index)
    assert {i: holders.get(i) for i in kept} == {i: [kept_shard] for i in kept}
    assert {i: holders.get(i) for i in moved} == {i: [moved_shard] for i in moved}

    where: dict[str, list[str]] = {}
    for md in sorted(docs.rglob("*.md")):
        rel = md.relative_to(docs).as_posix()
        for line in md.read_text().splitlines():
            where.setdefault(line, []).append(rel)
    shard_of = {i: kept_shard for i in kept}
    shard_of.update({i: moved_shard for i in moved})
    assert {i: where.get(declared[i]) for i in shard_of} == {i: [shard_of[i]] for i in shard_of}
    for shard, shard_leads in leads.items():
        for lead in shard_leads:
            assert [rel for line, rels in where.items() if line.startswith(lead)
                    for rel in rels] == [shard], lead
    return set(index)


def test_the_real_index_keeps_s_apart_from_t_z_and_every_row_once():
    """#1275: the S-Z shard outgrew the index ceiling and splits at `T`; the
    manifest declares `doctrine/invariants-s.md` and `doctrine/invariants-t-z.md`
    in place of `doctrine/invariants-s-z.md`. See `_assert_real_split`."""
    index = _assert_real_split("S", "T", None, "doctrine/invariants-s.md",
                               "doctrine/invariants-t-z.md", SPLIT_LEADS)
    assert "doctrine/invariants-s-z.md" not in index


def test_the_real_index_keeps_a_b_apart_from_c_d_and_every_row_once():
    """The A-D shard outgrew the index ceiling and splits at `C`: the entry point
    `doctrine/invariants.md` keeps A-B under that title and `doctrine/invariants-c-d.md`
    takes C-D. See `_assert_real_split`."""
    _assert_real_split("A", "C", "E", "doctrine/invariants.md",
                       "doctrine/invariants-c-d.md", AB_CD_SPLIT_LEADS)
    docs = REPO_ROOT / "docs"
    assert (docs / "doctrine/invariants.md").read_text().startswith("# Invariants (A-B)\n")
    assert (docs / "doctrine/invariants-c-d.md").read_text().startswith("# Invariants (C-D)\n")


def test_the_real_index_keeps_f_j_apart_from_k_m_and_every_row_once():
    """#1697: the F-M shard outgrew the index ceiling and splits at `K`; the
    manifest declares `doctrine/invariants-f-j.md` and `doctrine/invariants-k-m.md`
    in place of `doctrine/invariants-f-m.md`. See `_assert_real_split`."""
    index = _assert_real_split("F", "K", "N", "doctrine/invariants-f-j.md",
                               "doctrine/invariants-k-m.md", FJ_KM_SPLIT_LEADS)
    assert "doctrine/invariants-f-m.md" not in index
    docs = REPO_ROOT / "docs"
    assert (docs / "doctrine/invariants-f-j.md").read_text().startswith("# Invariants (F-J)\n")
    assert (docs / "doctrine/invariants-k-m.md").read_text().startswith("# Invariants (K-M)\n")

# --- a manifest that fails to load renders nothing (#812) ---------------------------

BROKEN_SHARD = "- doc: [unclosed\n"

GENERATED = [
    "README.md",
    "architecture/turn-loop.md",
    "contributing/doc-contract.md",
    "doctrine/invariants-c-d.md",
    "doctrine/invariants-e.md",
    "doctrine/invariants-f-j.md",
    "doctrine/invariants-k-m.md",
    "doctrine/invariants-n-pk.md",
    "doctrine/invariants-pl-pq.md",
    "doctrine/invariants-pr-r.md",
    "doctrine/invariants-s.md",
    "doctrine/invariants-t-z.md",
    "doctrine/invariants.md",
    "doctrine/publishing.md",
    "llms.txt",
]


def _generated_bytes(root: Path) -> dict[str, bytes]:
    return {rel: (root / "docs" / rel).read_bytes() for rel in GENERATED}


def _fresh_corpus_then_break_the_shard(tmp_path: Path) -> tuple[Path, dict[str, bytes]]:
    """A sharded corpus whose generated navigation is CURRENT, then one shard made
    unparsable. Current first, because the seeded skeleton is stale by construction
    and the point is to tell a broken manifest apart from stale navigation."""
    root = _sharded_corpus(tmp_path, ENTRY)
    assert verify_docs.write_nav(root) == GENERATED
    assert verify_docs.stale_nav(root) == []
    before = _generated_bytes(root)
    (root / "docs" / "manifest.d" / "architecture.yaml").write_text(BROKEN_SHARD)
    return root, before


def test_write_nav_refuses_an_unloadable_shard_without_writing(tmp_path):
    """Pins INV-DOC-010's seam half. Red at the pre-fix tree: `_documents()` discards the
    loader's problem, so `write_nav` does not raise and rewrites the four corpus-wide
    artifacts from an empty document list."""
    root, before = _fresh_corpus_then_break_the_shard(tmp_path)
    with pytest.raises(RuntimeError) as excinfo:
        verify_docs.write_nav(root)
    assert type(excinfo.value).__name__ == "ManifestLoadError"
    problems = excinfo.value.problems
    assert len(problems) == 1
    assert problems[0].count("docs/manifest.d/architecture.yaml") == 1
    assert "is not valid YAML:" in problems[0]
    assert "expected ',' or ']'" in problems[0]
    assert _generated_bytes(root) == before


def test_bare_cli_reports_a_broken_shard_before_navigation_staleness(tmp_path, monkeypatch, capsys):
    """Pins INV-DOC-010's ordering half. Red at the pre-fix tree: `stale_nav` renders an
    empty corpus before `verify()` runs, so the bare run prints the stale-navigation
    finding with the destructive remedy and never names the shard or the YAML error."""
    root, before = _fresh_corpus_then_break_the_shard(tmp_path)
    monkeypatch.setattr(sys, "argv", ["verify_docs", str(root)])
    rc = verify_docs.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert out.count("✗ ") == 1
    assert out.count("docs/manifest.d/architecture.yaml is not valid YAML:") == 1
    assert out.count("expected ',' or ']'") == 1
    assert out.count("1 problem(s).") == 1
    assert out.count("generated navigation is stale") == 0
    assert out.count("run: python -m scripts.verify_docs . --write-nav") == 0
    assert _generated_bytes(root) == before


def test_manifest_load_failure_precedes_report_and_write_nav(tmp_path, monkeypatch, capsys):
    """Pins INV-DOC-010's write half through the CLI. Red at the pre-fix tree: `--report`
    prints `0 files, 0.0 KB total`, `--write-nav` regenerates the four corpus-wide
    artifacts from an empty corpus and changes their bytes, and only then does `verify()`
    report the shard error."""
    root, before = _fresh_corpus_then_break_the_shard(tmp_path)
    monkeypatch.setattr(sys, "argv", ["verify_docs", str(root), "--report", "--write-nav"])
    rc = verify_docs.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert out.count("✗ ") == 1
    assert out.count("docs/manifest.d/architecture.yaml is not valid YAML:") == 1
    assert out.count("expected ',' or ']'") == 1
    assert out.count("1 problem(s).") == 1
    assert out.count("files, ") == 0
    assert out.count(" KB  ") == 0
    assert out.count("✓ regenerated docs/") == 0
    assert out.count("generated navigation is stale") == 0
    assert _generated_bytes(root) == before


# --- the base-aware size trigger (#722) ----------------------------------------------
#
# The ceiling is a tripwire measured against a base, not a tree-state prohibition:
# the change that crosses it lands (visibly), the next change touching the
# over-ceiling document — its file or its manifest row — must split it first, and
# no document is born over the ceiling. Without a base, size is measured and
# reported, never failed; the enforcing caller is the pull-request check, which
# passes the merge-base.

BIG = "# Turn loop\n" + CODE_WINS + "x" * 26_000 + SOURCEMAP
SMALL = "# Turn loop\n" + CODE_WINS + SOURCEMAP


def _commit(root: Path, message: str = "c") -> str:
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "commit.gpgsign=false", "commit", "-q",
         "--no-verify", "-m", message],
        check=True,
    )
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_tree_mode_reports_an_over_ceiling_document_without_failing(tmp_path):
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    assert verify_docs.verify(root) == []
    problems, notices = verify_docs.check_ceilings(root)
    assert problems == []
    assert any("turn-loop.md" in n and "25 KB ceiling" in n for n in notices)


def test_the_warn_tier_is_gone():
    """The 20 KB warn band was a second, stricter size regime holding previously
    split documents below everyone else's ceiling; the uniform ceiling is the
    only size rule left."""
    assert not hasattr(verify_docs, "WARN_BYTES")
    assert not hasattr(verify_docs, "warnings")


def test_a_document_under_the_ceiling_yields_no_size_finding(tmp_path):
    body = "# Turn loop\n" + CODE_WINS + "x" * 21_000 + SOURCEMAP
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": body})
    assert verify_docs.check_ceilings(root) == ([], [])


def test_a_first_crossing_lands_with_a_notice(tmp_path):
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": SMALL})
    base = _commit(root)
    (root / "docs" / "architecture" / "turn-loop.md").write_text(BIG)
    _commit(root)
    assert verify_docs.verify(root, base=base) == []
    problems, notices = verify_docs.check_ceilings(root, base=base)
    assert problems == []
    assert any("turn-loop.md" in n and "crossed" in n for n in notices)


def test_a_touched_document_past_the_ceiling_at_the_base_fails(tmp_path):
    """Pins INV-DOC-007's enforced core, with test_a_document_born_over_the_ceiling_fails.
    Red case demonstrated: disabling the touched-over-at-base arm fails this test."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    base = _commit(root)
    (root / "docs" / "architecture" / "turn-loop.md").write_text(BIG + "more\n")
    _commit(root)
    assert any(
        "turn-loop.md" in p and "split it first" in p
        for p in verify_docs.verify(root, base=base)
    )


def test_a_touched_document_brought_back_under_the_ceiling_passes(tmp_path):
    """The obligation is discharged by ending under the ceiling — whether that
    took a split or a trim is the reviewers' judgment, not the machine's."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    base = _commit(root)
    (root / "docs" / "architecture" / "turn-loop.md").write_text(SMALL)
    _commit(root)
    assert verify_docs.verify(root, base=base) == []
    assert verify_docs.check_ceilings(root, base=base) == ([], [])


def test_an_untouched_document_past_the_ceiling_at_the_base_is_a_notice(tmp_path):
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    base = _commit(root)
    (root / "casa" / "a.py").write_text(
        "class A:\n    def b(self):\n        pass\n# touched elsewhere\n"
    )
    _commit(root)
    problems, notices = verify_docs.check_ceilings(root, base=base)
    assert problems == []
    assert any("turn-loop.md" in n and "untouched" in n for n in notices)
    assert verify_docs.verify(root, base=base) == []


NEW_ROW = """
- doc: architecture/big.md
  summary: Newly added.
  when_changing: nothing yet
"""


def test_a_document_born_over_the_ceiling_fails(tmp_path):
    """Pins INV-DOC-007's enforced core, with test_a_touched_document_past_the_ceiling_at_the_base_fails.
    Red case demonstrated: disabling the born-over arm fails this test."""
    root = _corpus(tmp_path)
    base = _commit(root)
    (root / "docs" / "architecture" / "big.md").write_text(BIG)
    manifest = root / "docs" / "manifest.yaml"
    manifest.write_text(manifest.read_text() + NEW_ROW)
    _commit(root)
    assert any(
        "big.md" in p and "born over" in p for p in verify_docs.verify(root, base=base)
    )


def test_a_renamed_over_ceiling_document_fails_as_born_over(tmp_path):
    """A rename or copy is a NEW PATH: there is no lineage tracking anywhere in
    this mechanism, so over-ceiling debt cannot be laundered through history
    geometry — the renamed document must be split before it first lands."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    base = _commit(root)
    subprocess.run(
        ["git", "-C", str(root), "mv",
         "docs/architecture/turn-loop.md", "docs/architecture/renamed.md"],
        check=True,
    )
    manifest = root / "docs" / "manifest.yaml"
    manifest.write_text(
        manifest.read_text().replace("architecture/turn-loop.md", "architecture/renamed.md")
    )
    _commit(root)
    assert any(
        "renamed.md" in p and "born over" in p for p in verify_docs.verify(root, base=base)
    )


def test_a_manifest_row_change_touches_an_over_ceiling_document(tmp_path):
    """"Touched" is the document's file OR its manifest row: the row is the other
    half of a document's identity, and a row-only change must not slide past an
    inherited over-ceiling document as not-its-business."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    base = _commit(root)
    manifest = root / "docs" / "manifest.yaml"
    manifest.write_text(
        manifest.read_text().replace(
            "How one inbound message becomes one agent turn.",
            "How one inbound message becomes exactly one agent turn.",
        )
    )
    _commit(root)
    assert any(
        "turn-loop.md" in p and "split it first" in p
        for p in verify_docs.verify(root, base=base)
    )


def test_the_tree_kind_binds_the_ceiling_on_a_kind_flip(tmp_path):
    """A manifest-only kind flip must not land an oversized document: the flip
    changes the row (touched) and the TREE kind's ceiling is the one that binds,
    so a 30 KB index reclassified as a document fails against 25 KB."""
    flip = (
        "- doc: architecture/big.md\n"
        "  kind: index\n"
        "  summary: Big.\n"
    )
    root = _corpus(tmp_path, manifest=flip, docs={"architecture/big.md": "x" * 30_000})
    base = _commit(root)
    manifest = root / "docs" / "manifest.yaml"
    manifest.write_text(
        manifest.read_text().replace(
            "  kind: index\n  summary: Big.\n",
            "  summary: Big.\n  when_changing: big things\n",
        )
    )
    _commit(root)
    assert any(
        "big.md" in p and "25 KB ceiling" in p and "split it first" in p
        for p in verify_docs.verify(root, base=base)
    )


def test_an_index_born_over_the_index_ceiling_fails(tmp_path):
    root = _corpus(tmp_path)
    base = _commit(root)
    (root / "docs" / "manifest.d").mkdir()
    (root / "docs" / "manifest.d" / "architecture.yaml").write_text(
        "[]\n" + "# pad\n" * 8000
    )
    manifest = root / "docs" / "manifest.yaml"
    manifest.write_text(manifest.read_text() + SHARD_META)
    _commit(root)
    assert any(
        "architecture.yaml" in p and "born over" in p and "40 KB index ceiling" in p
        for p in verify_docs.verify(root, base=base)
    )


def test_an_unresolvable_base_is_a_refusal(tmp_path):
    """--base is validated eagerly: a wiring mistake in the enforcing caller must
    surface on the first pull request, not on the first crossing."""
    root = _corpus(tmp_path)
    _commit(root)
    assert any("does not resolve" in p for p in verify_docs.verify(root, base="0" * 40))


def test_an_unreadable_base_object_is_a_refusal_not_a_birth(tmp_path):
    """Absent and unreadable are different answers: a missing base object must
    refuse, never read as "the path is new at the base"."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    base = _commit(root)
    blob = subprocess.run(
        ["git", "-C", str(root), "rev-parse", f"{base}:docs/architecture/turn-loop.md"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    (root / "docs" / "architecture" / "turn-loop.md").write_text(BIG + "more\n")
    _commit(root)
    loose = root / ".git" / "objects" / blob[:2] / blob[2:]
    assert loose.exists(), "the base blob must be loose for this construction"
    loose.chmod(0o644)
    loose.unlink()
    problems = verify_docs.verify(root, base=base)
    assert any("turn-loop.md" in p and "unreadable" in p for p in problems)
    assert not any("born over" in p for p in problems)


def test_an_unreadable_base_tree_is_a_refusal_not_a_birth(tmp_path):
    """The other unreadable shape: a missing TREE object makes ls-tree fail
    outright (a missing blob still lists, with an unparseable size — the case
    above). Both must refuse; neither may read as "the path is new at the base"."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    base = _commit(root)
    tree = subprocess.run(
        ["git", "-C", str(root), "rev-parse", f"{base}:docs/architecture"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    (root / "docs" / "architecture" / "turn-loop.md").write_text(BIG + "more\n")
    _commit(root)
    loose = root / ".git" / "objects" / tree[:2] / tree[2:]
    assert loose.exists(), "the base tree must be loose for this construction"
    loose.unlink()
    problems = verify_docs.verify(root, base=base)
    assert any("turn-loop.md" in p and "unreadable" in p for p in problems)
    assert not any("born over" in p for p in problems)


def test_an_unparseable_base_manifest_is_a_refusal(tmp_path):
    """The manifest-row half of "touched" cannot be answered without the base
    rows; guessing either way would fail open or fail wrong."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    manifest = root / "docs" / "manifest.yaml"
    good = manifest.read_text()
    manifest.write_text("- doc: [unclosed\n")
    base = _commit(root)
    manifest.write_text(good)
    _commit(root)
    problems = verify_docs.verify(root, base=base)
    assert any("cannot tell" in p and "manifest row" in p for p in problems)


def test_an_unparseable_base_manifest_refuses_with_nothing_over_ceiling(tmp_path):
    """Eager, like the base-commit check: the refusal must fire on the first
    pull request that meets an unreadable base manifest, not only when an
    over-ceiling document happens to need its row compared."""
    root = _corpus(tmp_path)
    manifest = root / "docs" / "manifest.yaml"
    good = manifest.read_text()
    manifest.write_text("- doc: [unclosed\n")
    base = _commit(root)
    manifest.write_text(good)
    _commit(root)
    problems = verify_docs.verify(root, base=base)
    assert any("cannot tell" in p and "manifest row" in p for p in problems)


def test_a_duplicate_key_base_row_is_a_refusal_not_untouched(tmp_path):
    """The base manifest must parse under the SAME duplicate-refusing loader as
    the tree's: plain safe_load keeps the last duplicate key, so an invalid
    base row form could parse equal to a clean head row and read as untouched
    — a green run over base state the verifier itself rejects."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    manifest = root / "docs" / "manifest.yaml"
    good = manifest.read_text()
    manifest.write_text(
        good.replace(
            "  when_changing: the turn lifecycle or turn timeouts\n",
            "  when_changing: nonsense\n"
            "  when_changing: the turn lifecycle or turn timeouts\n",
        )
    )
    base = _commit(root)
    manifest.write_text(good)
    _commit(root)
    problems, notices = verify_docs.check_ceilings(root, base=base)
    assert any("cannot tell" in p and "manifest row" in p for p in problems)
    assert not any("untouched" in n for n in notices)


def test_a_representation_only_row_change_is_not_a_touch(tmp_path):
    """Row identity is what consumers PARSE: re-quoting a scalar changes no
    consumed semantic (the ceiling-binding kind included), so it must not turn
    an inherited over-ceiling document into this change's business. A semantic
    row change stays a touch — test_a_manifest_row_change_touches_an_over_ceiling_document
    pins that side."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    base = _commit(root)
    manifest = root / "docs" / "manifest.yaml"
    assert "  when_changing: the turn lifecycle or turn timeouts\n" in manifest.read_text()
    manifest.write_text(
        manifest.read_text().replace(
            "  when_changing: the turn lifecycle or turn timeouts\n",
            '  when_changing: "the turn lifecycle or turn timeouts"\n',
        )
    )
    _commit(root)
    problems, notices = verify_docs.check_ceilings(root, base=base)
    assert problems == []
    assert any("turn-loop.md" in n and "untouched" in n for n in notices)


def test_cli_base_equals_form_reaches_the_size_check(tmp_path, monkeypatch, capsys):
    """`--base=<sha>` must behave exactly like `--base <sha>` — a silently
    dropped flag would disarm the only enforcing size check with a green exit."""
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    verify_docs.write_nav(root)
    base = _commit(root)
    (root / "docs" / "architecture" / "turn-loop.md").write_text(BIG + "words\n")
    verify_docs.write_nav(root)
    _commit(root)
    monkeypatch.setattr(sys, "argv", ["verify_docs", str(root), f"--base={base}"])
    assert verify_docs.main() == 1
    assert "split it first" in capsys.readouterr().out


def test_cli_base_with_no_value_refuses(tmp_path, monkeypatch, capsys):
    root = _corpus(tmp_path)
    verify_docs.write_nav(root)
    monkeypatch.setattr(sys, "argv", ["verify_docs", str(root), "--base"])
    assert verify_docs.main() == 1
    assert "--base needs a value" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["verify_docs", str(root), "--base="])
    assert verify_docs.main() == 1
    assert "--base needs a value" in capsys.readouterr().out


def test_cli_base_flag_reaches_the_size_check(tmp_path, monkeypatch, capsys):
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    verify_docs.write_nav(root)
    base = _commit(root)
    (root / "docs" / "architecture" / "turn-loop.md").write_text(BIG + "words\n")
    verify_docs.write_nav(root)
    _commit(root)
    monkeypatch.setattr(sys, "argv", ["verify_docs", str(root), "--base", base])
    assert verify_docs.main() == 1
    assert "split it first" in capsys.readouterr().out


def test_cli_without_base_reports_and_passes(tmp_path, monkeypatch, capsys):
    root = _corpus(tmp_path, docs={"architecture/turn-loop.md": BIG})
    verify_docs.write_nav(root)
    monkeypatch.setattr(sys, "argv", ["verify_docs", str(root)])
    assert verify_docs.main() == 0
    assert "25 KB ceiling" in capsys.readouterr().out


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_impact_refuses_a_zero_byte_stdin():
    """A bare `--impact` (stdin /dev/null) used to print nothing and exit 0,
    recording an empty impact set as a clean one. Zero bytes is now a refusal
    that names the piped form."""
    r = subprocess.run(
        [sys.executable, "-m", "scripts.verify_docs", ".", "--impact"],
        cwd=REPO_ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "zero bytes" in r.stdout and "git diff --name-only" in r.stdout


def test_impact_accepts_an_empty_diff_piped_as_a_newline():
    """docs_impact.sh pipes at least one newline even when nothing changed —
    an empty DIFF must stay a clean empty impact set, not a refusal."""
    r = subprocess.run(
        [sys.executable, "-m", "scripts.verify_docs", ".", "--impact"],
        cwd=REPO_ROOT, input="\n", capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == ""


def test_the_job_ledger_documents_are_named_when_job_registry_changes():
    """A change to the job registry names the documents whose rules it carries:
    the ledger's own (`jobs-and-delivery.md`) and what a finished delegation
    still owes its creator (`delegation-announcements.md`). `related` links do
    not participate in impact resolution, so each is named only through a
    `covers` claim.
    """
    impact = sorted(verify_docs.impacted_docs(
        REPO_ROOT, ["casa/rootfs/opt/casa/job_registry.py"]))

    assert impact.count("architecture/jobs-and-delivery.md") == 1, impact
    assert impact.count("architecture/delegation-announcements.md") == 1, impact


# --- #707 + #646: a document's declared ownership expressed as a `covers` claim ------
#
# Both issues are one mechanism at different sites: `_claimants` reads `covers` and
# NOTHING else, so ownership recorded in `docs/coverage.yaml`, in `defines_invariants`
# or in prose is invisible to `--impact`. A module its owning document genuinely rules
# on could change with `--impact` naming no document at all and both corpus gates
# green. These tests are REAL-CORPUS on purpose: a synthetic `tmp_path` manifest passes
# at every base and pins nothing, because the defect is missing data in the published
# corpus rather than a fault in the verifier.
#
# THIS REGION'S PROSE MAKES NO CLAIM ABOUT CORPUS STATE — no count, and no word
# stating a quantity, a rate or a trend either. Four review rounds of this change
# each found the same defect shape at a different site: a hand-written claim about
# the corpus, true when typed and false by the time it was read. The first three were
# figures (anchors per document, documents per source file, invariants per document).
# The fourth was the attempted cure for the first three — "growing", "several",
# "busiest", "often", "gain more over time" — which is the same claim with the
# number removed, still unchecked and still falsifiable by an unrelated author
# adding or removing an anchor.
#
# So the rule for anything added here is: state only what is STRUCTURALLY true of
# the mechanism, never what happens to be true of today's corpus. The tables below
# carry the pairs, the verifier carries the anchors, and measurements of what a
# change did belong in that change's commit message, which is dated by construction
# and read by a gate.
#
# Scope, stated so it is not over-read: this table claims exactly the (source file,
# owning document) pairs listed in it. It asserts nothing about any other anchor
# anywhere in the corpus. A corpus-wide "no undeclared anchor" pin was tried and cut:
# closing that class would bind these tests to the ENTIRE `covers` list of each of the
# five documents edited here rather than to the rows declared below, so a later
# author's legitimate anchor on an unrelated file would fail THESE tests — including
# anchors this change never owned. The general gap behind that — the
# corpus has nothing preventing a document from claiming any resolvable symbol in any
# file — is #787, and is not introduced here.

# (source file, owning document, the enforcement points that document claims IN it)
_DECLARED_OWNERSHIP = [
    ("casa/rootfs/opt/casa/delegated_memory.py", "architecture/memory-capture.md",
     ["role_writes_memory", "notice_from_excluded_role", "capture_post_line"]),
    ("casa/rootfs/opt/casa/config.py", "architecture/configuration.md",
     ["AgentConfig"]),
    ("casa/rootfs/opt/casa/config.py", "architecture/config-reconciliation.md",
     ["_EnvSafeLoader", "_construct_env_scalar", "load_yaml_with_env",
      "text_has_lone_placeholder", "load_yaml_declared_text",
      "dump_yaml_declared_text"]),
    ("casa/rootfs/opt/casa/agent_loader.py", "architecture/config-reconciliation.md",
     ["parse_yaml_text"]),
    ("casa/rootfs/opt/casa/reminders.py", "architecture/config-reconciliation.md",
     ["remove_entry"]),
    ("casa/rootfs/opt/casa/tools.py", "architecture/memory-scoping.md",
     ["_origin_clearance_markers"]),
    ("casa/rootfs/opt/casa/channels/telegram.py", "architecture/memory-scoping.md",
     ["TelegramChannel.handle_update"]),
]
# (The internal_handlers.py row — the /internal/tools/call handler — went with
# that route when the claude_code driver was removed.)


def _covers_by_doc():
    """The real corpus's `covers` lists, through the verifier's own shard-aware
    loader — never a hand-rolled YAML read, which would test a different map from
    the one `--impact` and the coverage ledger consult."""
    entries, problems = verify_docs._load_entries(REPO_ROOT / "docs")
    assert problems == [], problems
    return {e["doc"]: (e.get("covers") or []) for e in entries
            if isinstance(e, dict) and isinstance(e.get("doc"), str)}


@pytest.mark.parametrize("source,doc,symbols", _DECLARED_OWNERSHIP,
                         ids=[f"{s.rsplit('/', 1)[-1]}->{d.rsplit('/', 1)[-1]}"
                              for s, d, _ in _DECLARED_OWNERSHIP])
def test_a_changed_enforcement_module_names_its_owning_document(source, doc, symbols):
    """#707/#646, the defect itself. At this change's base `--impact` named no
    document at all for `delegated_memory.py` or `config.py`, and named neither
    `memory-scoping.md` nor `config-reconciliation.md` for any of the modules
    enforcing the invariants those two documents declare. Past tense and base
    scope are the point: this test is green at the head, so a present-tense claim
    here would tell a reader that a gap this range closed is still open.

    `count(doc) == 1` and not an exact set: this pin's scope is the one pair in its
    row, and every other claimant of the same file is outside that scope. An
    exact-set assertion would couple the pin to those other claimants, so any
    unrelated change that anchored or unanchored one of these files would fail
    THESE tests — turning the pin into that author's blocker.
    """
    impact = sorted(verify_docs.impacted_docs(REPO_ROOT, [source]))

    assert impact.count(doc) == 1, impact


@pytest.mark.parametrize("source,doc,symbols", _DECLARED_OWNERSHIP,
                         ids=[f"{s.rsplit('/', 1)[-1]}->{d.rsplit('/', 1)[-1]}"
                              for s, d, _ in _DECLARED_OWNERSHIP])
def test_an_owning_document_claims_exactly_its_enforcement_points(source, doc, symbols):
    """The edge above is file-grained, so ONE anchor anywhere in the file satisfies
    it — which would let the enforcement points drift silently underneath a green
    impact test. This pins which symbols each document claims in each file it owns.

    `Counter` equality rather than set equality: it rejects a missing anchor, a
    substituted one, an extra one and a duplicated one, and a duplicate `covers`
    entry is the one of those four that a set comparison hides.
    """
    covers = _covers_by_doc()[doc]
    actual = Counter(a for a in covers if verify_docs.parse_anchor(a)[0] == source)
    expected = Counter(f"{source}::{sym}" for sym in symbols)

    assert actual == expected, actual

