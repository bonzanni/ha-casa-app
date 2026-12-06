#!/usr/bin/env bash
# Behavioural harness for scripts/docs_impact.sh — the documentation-drift gate.
#
# The gate runs in two places (scripts/gate.sh at pre-push, docs.yml as backstop)
# and both call this one script, so testing the script tests what ships. Earlier
# revisions of this harness sliced the logic out of the workflow YAML by string
# markers; extracting the logic into a script retired that fragility.
#
# The cases below drive the waiver half — parsing, reason quality, per-document
# scope, which commit is read — by calling the script's own parsing block against
# synthetic commits. The surrounding impacted/touched/deleted decision is driven
# with injected values, standing in for what the manifest and the diff produce.
#
# Run: bash tests/test_docs_impact_ack.sh
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

fails=0
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1"; shift; [ $# -gt 0 ] && printf '%s\n' "$@" | sed 's/^/       /'; fails=$((fails + 1)); }

# The decision, lifted from the SCRIPT (not from YAML): everything from the waiver
# collection to the final refusal. Anchored on lines that are themselves
# load-bearing, so a restructure fails loudly instead of testing nothing.
extract_block() {
  python3 - "$repo_root" <<'PY_INNER'
import pathlib, sys
src = (pathlib.Path(sys.argv[1]) / "scripts/docs_impact.sh").read_text()
start = ': > "$tmp/acked.txt"'
if start not in src:
    raise SystemExit("harness: waiver block start marker not found — "
                     "scripts/docs_impact.sh was restructured; update this harness")
block = src[src.index(start):].rstrip()
for needle in ('"$tmp/missing.txt"', 'acked.txt', '$impacted', 'ack_commit',
               'non_tip', 'contradictory', 'none_claimed', '$base'):
    if needle not in block:
        raise SystemExit(f"harness: extracted block lost {needle!r} — "
                         "the decision moved out of the slice")
print(block)
PY_INNER
}

block="$(extract_block)"

# Drive the block with a given impacted/touched/deleted set.
run_block() {  # run_block <impacted> <touched> <deleted>   [ack_commit in env]
  ( set -euo pipefail
    cd "$work/repo"
    tmp="$work/run"; rm -rf "$tmp"; mkdir -p "$tmp"
    err() { echo "docs-impact: $*" >&2; }
    impacted="$1" touched="$2" deleted="$3"
    ack_commit="${ack_commit-$(git rev-parse HEAD)}"
    # #685: the block now scans merge-base(base, ack)..ack for waiver lines in
    # commits other than the ack. `main` is what reset_pr branches from, so it
    # is the natural base for every case below.
    base="${base-main}"
    eval "$block" )
}

expect() {  # expect <name> <ok|fail> <impacted> <touched> <deleted> [needle]
  local name="$1" want="$2" imp="$3" tch="$4" del="$5" needle="${6:--}" rc=0 out
  out="$(run_block "$imp" "$tch" "$del" 2>&1)" || rc=$?
  if [ "$want" = ok ] && [ "$rc" -ne 0 ]; then fail "$name (wanted pass, rc=$rc)" "$out"; return; fi
  if [ "$want" = fail ] && [ "$rc" -eq 0 ]; then fail "$name (wanted failure)" "$out"; return; fi
  if [ "$needle" != "-" ] && ! printf '%s' "$out" | grep -qF -- "$needle"; then
    fail "$name (missing '$needle')" "$out"; return
  fi
  pass "$name"
}

git init -q "$work/repo"
cd "$work/repo"
# Deliberately not address-shaped: this repo's pre-commit hook refuses anything
# matching an email pattern, and git does not validate the field.
git config user.email harness; git config user.name harness
git commit -q --allow-empty -m "base"
git branch -M main
tip() { git commit -q --allow-empty -m "$1"; }
reset_pr() { git checkout -q main; git checkout -q -B pr; }

D1=architecture/telegram.md
D2=architecture/turn-loop.md

# --- the gate still bites -------------------------------------------------
reset_pr; tip "change with no waiver"
expect "unwaived impacted doc fails" fail "$D1" "" "" "these docs claim it but did not change"

reset_pr; tip "change

Docs-impact: none — the impacted document is updated in this very change"
expect "touched doc satisfies the gate" ok "$D1" "$D1" ""

# --- a well-formed waiver -------------------------------------------------
reset_pr; tip "change

Docs-impact: $D1 — none, the claimed symbols were not modified"
expect "reasoned waiver accepted" ok "$D1" "" "" "acknowledged for $D1"

# --- reasons that are not reasons ----------------------------------------
reset_pr; tip "change

Docs-impact: $D1"
expect "no separator rejected" fail "$D1" "" "" "needs"

reset_pr; tip "change

Docs-impact: $D1 —"
expect "separator with nothing after it rejected" fail "$D1" "" "" "no real reason"

reset_pr; tip "change

Docs-impact: $D1 — ."
expect "punctuation-only reason rejected" fail "$D1" "" "" "no real reason"

reset_pr; tip "change

Docs-impact: $D1 — --"
expect "second separator as reason rejected" fail "$D1" "" "" "no real reason"

reset_pr; tip "change

Docs-impact: $D1 — $D1"
expect "doc name echoed back rejected" fail "$D1" "" "" "no real reason"

reset_pr; tip "change

Docs-impact: $D1 - still accurate here"
expect "plain hyphen separator accepted" ok "$D1" "" "" "acknowledged for $D1"

# --- no blanket waiver ----------------------------------------------------
reset_pr; tip "change

Docs-impact: $D1 — reason one"
expect "one waiver does not cover a second doc" fail "$D1
$D2" "" "" "$D2"

reset_pr; tip "change

Docs-impact: $D1 — reason one
Docs-impact: $D2 — reason two"
expect "per-document waivers cover both" ok "$D1
$D2" "" ""

# --- several documents may share one line, each still named (#787) --------
reset_pr; tip "change

Docs-impact: $D1 $D2 — the claimed symbols in the changed file are unchanged"
expect "a list waiver covers every named document" ok "$D1
$D2" "" "" "acknowledged for $D2"

reset_pr; tip "change

Docs-impact: $D1, $D2 — same reason, comma-separated"
expect "a comma-separated list is accepted" ok "$D1
$D2" "" "" "ack_unique=2"

reset_pr; tip "change

Docs-impact: $D1 $D2 — one of these is in fact updated"
expect "a list naming an updated document is refused" fail "$D1
$D2" "$D2" "" "contradictory=1"

reset_pr; tip "change

Docs-impact: $D1 $D2 — one of these is not impacted"
expect "a list naming an unimpacted document is refused" fail "$D1" "" "" "irrelevant=1"

reset_pr; tip "change

Docs-impact: $D1 $D1 — the same document listed twice"
expect "a document listed twice on one line is refused" fail "$D1" "" "" "duplicate=1"

reset_pr; tip "change

Docs-impact: $D1 $D2 — shared reason
Docs-impact: $D2 — and again on its own line"
expect "a listed document waived again is refused" fail "$D1
$D2" "" "" "duplicate=1"

reset_pr; tip "change

Docs-impact: none $D1 — none cannot be listed"
expect "none inside a list is refused" fail "$D1" "" "" "stands alone"

reset_pr; tip "change

Docs-impact: $D1 $D2"
expect "a list with no separator is refused" fail "$D1
$D2" "" "" "needs"

reset_pr; tip "change

Docs-impact: $D1 $D2 — $D2"
expect "a list whose reason echoes one of its names is refused" fail "$D1
$D2" "" "" "no real reason"

# Terra r1: two single-document shapes the list parse must not break.
reset_pr; tip "change

Docs-impact: -odd/a.md — a path that starts with a dash is still a name"
expect "a first token starting with a dash is a document" ok "-odd/a.md" "" "" "acknowledged for -odd/a.md"

reset_pr; tip "change

Docs-impact: architecture/a,b.md — a comma inside a path keeps the path whole"
expect "a comma inside a path does not split it" ok "architecture/a,b.md" "" "" "ack_unique=1"

# Terra r2: a dash-led name later in a list is a name, never the separator.
reset_pr; tip "change

Docs-impact: $D1 -odd/a.md — the second name begins with a dash"
expect "a dash-led name later in a list is checked as a name" fail "$D1" "" "" "irrelevant=1"

reset_pr; tip "change

Docs-impact: $D1 -odd/a.md — the second name begins with a dash"
expect "a dash-led listed name the change updates is refused" fail "$D1
-odd/a.md" "-odd/a.md" "" "contradictory=1"

reset_pr; tip "change

Docs-impact: $D1 —glued to the reason"
expect "a separator glued to a word is refused" fail "$D1" "" "" "needs"

# Astra r2: a token of commas alone is not list punctuation to drop.
reset_pr; tip "change

Docs-impact: none ,, — a stray token beside none"
expect "a comma-only token beside none is refused" fail "" "" "" "stray"

reset_pr; tip "change

Docs-impact: ,, $D1 — a stray token before a name"
expect "a comma-only first token is refused" fail "$D1" "" "" "stray"

# Astra r3: a touched list larger than a pipe buffer must still be read whole
# (a pipe into grep -q took SIGPIPE under pipefail and read as "not touched").
big_touched="$(printf '%s\n' "$D1"; for i in $(seq 1 3200); do printf 'architecture/padding-%05d-%s.md\n' "$i" xxxxxxxxxxxxxxxxxx; done)"
reset_pr; tip "change

Docs-impact: $D1 $D2 — one of these is in fact updated"
expect "a waived document found in a large touched list is refused" fail "$D1
$D2" "$big_touched" "" "contradictory=1"

# Astra r4/r5: names are sorted and counted as bytes. A Latin-1 repository
# delivers a raw 0xff byte through `git log`; a name made of that byte alone
# holds no valid UTF-8 character and must still be counted and checked.
reset_pr
git config i18n.commitEncoding ISO-8859-1
git config i18n.logOutputEncoding ISO-8859-1
git commit -q --allow-empty -F - <<EOF_MSG
$(printf 'change\n\nDocs-impact: %s \377 -- still accurate' "$D1")
EOF_MSG
LC_ALL=C.UTF-8 expect "a name with no valid character is counted" fail "$D1" "" "" "ack_unique=2"
git config --unset i18n.commitEncoding
git config --unset i18n.logOutputEncoding

# Astra r6: a renamed claimed source must still list its OLD path, or the
# document the base manifest says covers it is never impacted. This lifts the
# script's own changed-path line and runs it over a real rename.
changed_line="$(grep -m1 -E '^changed="\$\(git ' "$repo_root/scripts/docs_impact.sh")"
[ -n "$changed_line" ] || fail "harness: changed-path line not found in the script"
reset_pr
printf 'surface\n' > old-surface.txt; git add old-surface.txt; git commit -q -m "base surface"
git branch -f rn-base HEAD
git mv old-surface.txt new-surface.txt; git commit -q -m "rename"
rn_out="$(base=rn-base; eval "$changed_line"; printf '%s\n' "$changed")"
if printf '%s\n' "$rn_out" | grep -qx 'old-surface.txt' && printf '%s\n' "$rn_out" | grep -qx 'new-surface.txt'; then
  pass "a rename lists both the old and the new path"
else
  fail "a rename lists both the old and the new path" "$rn_out"
fi
git branch -D -q rn-base

# Astra r4: under en_US.UTF-8, GNU sort ranks these two distinct names equal,
# so an unscoped `sort -u` kept one and the other skipped its checks. It needs
# GNU sort (Ubuntu 26.04's default sort is uutils, which breaks ties by bytes;
# its GNU one is `gnusort`) and the locale; without either the case says SKIP.
gnu_sort_dir=""
if sort --version 2>/dev/null | head -1 | grep -q 'GNU coreutils'; then
  gnu_sort_dir=native
elif command -v gnusort >/dev/null 2>&1; then
  gnu_sort_dir="$work/gnu-sort"; mkdir -p "$gnu_sort_dir"
  ln -sf "$(command -v gnusort)" "$gnu_sort_dir/sort"
  command -v gnuuniq >/dev/null 2>&1 && ln -sf "$(command -v gnuuniq)" "$gnu_sort_dir/uniq"
fi
if [ -z "$gnu_sort_dir" ]; then
  echo "SKIP names a UTF-8 collation ranks equal are both checked (no GNU sort)"
elif ! locale -a 2>/dev/null | grep -qix 'en_US.utf-\?8'; then
  echo "SKIP names a UTF-8 collation ranks equal are both checked (no en_US.UTF-8 locale)"
else
  reset_pr; tip "change

Docs-impact: architecture/🫠.md architecture/🫡.md — two distinct names"
  if [ "$gnu_sort_dir" = native ]; then
    LC_ALL=en_US.UTF-8 expect "names a UTF-8 collation ranks equal are both checked" \
      fail "architecture/🫠.md" "" "" "irrelevant=1"
  else
    PATH="$gnu_sort_dir:$PATH" LC_ALL=en_US.UTF-8 expect "names a UTF-8 collation ranks equal are both checked" \
      fail "architecture/🫠.md" "" "" "irrelevant=1"
  fi
fi

# #1779: a non-ASCII path is listed as itself, never quoted and escaped, in the
# changed, touched and deleted lists alike. Lifts the script's own lines.
lists_code="$(grep -E '^(changed|touched|deleted)="\$\(git ' "$repo_root/scripts/docs_impact.sh")"
[ "$(printf '%s\n' "$lists_code" | grep -c .)" = 3 ] || fail "harness: expected 3 path-list lines" "$lists_code"
reset_pr
mkdir -p docs; printf 'removed doc\n' > "docs/ü.md"; git add -A; git commit -q -m "base doc"
git branch -f qp-base HEAD
printf 'x\n' > café.py; printf 'y\n' > "docs/é.md"; git rm -q "docs/ü.md"
git add -A; git commit -q -m "non-ascii paths"
qp_out="$(base=qp-base; eval "$lists_code"
  printf '%s\n' "$changed" | sed 's/^/changed:/'
  printf '%s\n' "$touched" | sed 's/^/touched:/'
  printf '%s\n' "$deleted" | sed 's/^/deleted:/')"
if grep -qx 'changed:café.py' <<< "$qp_out" \
   && grep -qx 'touched:é.md' <<< "$qp_out" \
   && grep -qx 'deleted:ü.md' <<< "$qp_out"; then
  pass "a non-ASCII path is listed as itself"
else
  fail "a non-ASCII path is listed as itself" "$qp_out"
fi
git branch -D -q qp-base; rm -rf docs

# #1779: a manifest file with no final newline must not swallow the next
# shard's first entry. Lifts the script's own base-manifest assembly.
shard_code="$(python3 - "$repo_root" <<'PY_SHARD'
import pathlib, sys
src = (pathlib.Path(sys.argv[1]) / "scripts/docs_impact.sh").read_text()
start = '  git show "$base:docs/manifest.yaml" > "$tmp/base-manifest.yaml"'
end = '      done\n'
i = src.index(start); j = src.index(end, i) + len(end)
print(src[i:j])
PY_SHARD
)"
reset_pr
mkdir -p docs/manifest.d
printf -- '- doc: a.md\n  covers: [a.py]\n# final comment' > docs/manifest.yaml
printf -- '- doc: b.md\n  covers: [b.py]\n' > docs/manifest.d/b.yaml
git add -A; git commit -q -m "manifest without a final newline"
sh_tmp="$work/shard-run"; rm -rf "$sh_tmp"; mkdir -p "$sh_tmp"
( tmp="$sh_tmp"; base=HEAD; set -euo pipefail; eval "$shard_code" )
if grep -qx -- '- doc: b.md' "$sh_tmp/base-manifest.yaml"; then
  pass "a shard after a file with no final newline keeps its first entry"
else
  fail "a shard after a file with no final newline keeps its first entry" "$(cat "$sh_tmp/base-manifest.yaml")"
fi
rm -rf docs

mkdir -p architecture; : > architecture/zz-glob-bait.md
reset_pr; tip "change

Docs-impact: architecture/* — a pattern is a name, never a glob"
expect "a glob token is not expanded into files" fail "$D1" "" "" "architecture/* is waived but"
rm -rf architecture

# --- a waiver may not contradict the diff it ships with -------------------
# RED CASE for #685 / INV-DOC-008 (specified by Terra, drive run 2026-08-25).
# With impacted == touched == {D1}, `I - T` is empty, so ANY waiver is
# necessarily contradictory. Before the fix this passes: the waiver parses,
# then the per-document loop finds D1 in `touched` and short-circuits before
# ever consulting acked.txt, so the claim is compared to no diff at all.
reset_pr; tip "change

Docs-impact: $D1 — prose reviewed, but document is updated"
expect "waiver for a touched impacted document is contradictory" \
  fail "$D1" "$D1" "" "contradictory=1"

# --- the waiver is a statement about the FINAL diff -----------------------
reset_pr
tip "change

Docs-impact: $D1 — considered at the time"
tip "a later commit that changed more"
expect "waiver in an earlier commit does not carry" fail "$D1" "" "" "non_tip=1"

git checkout -q main
tip "base-side waiver

Docs-impact: $D1 — waived on main"
git checkout -q -B pr; tip "change with no waiver of its own"
expect "base-side waiver does not carry" fail "$D1" "" "" "did not change"

# --- an indented example is prose, not a waiver ---------------------------
reset_pr; tip "document the mechanism

Write it like this:
    Docs-impact: $D1 — some reason"
expect "indented example is not a waiver" fail "$D1" "" "" "did not change"

# --- a deleted claimant is refused outright -------------------------------
reset_pr; tip "change"
expect "deleting a claimant is refused" fail "$D1" "" "$D1" "deleted in the same change"

# --- document names match WHOLE, never as substrings ----------------------
# Terra r2 found the harness blind to `grep -qxF` decaying to `grep -qF`: with
# no name that contains another, substring matching passes every case. These
# two pin it on both the waiver and the touched paths.
# SUPER must genuinely CONTAIN SUB, or the case proves nothing: the realistic
# form is a waiver written with the `docs/` prefix the impacted list never uses.
SUB=architecture/memory.md
SUPER=docs/architecture/memory.md
case "$SUPER" in *"$SUB"*) ;; *) fail "harness bug: SUPER does not contain SUB"; esac
reset_pr; tip "change

Docs-impact: $SUPER — written with the wrong path form"
expect "waiver naming a superstring path does not cover the document" fail "$SUB" "" "" "irrelevant=1"

reset_pr; tip "change"
expect "touching a superstring path does not cover the document" fail "$SUB" "$SUPER" "" "$SUB"

# --- the production checkout is a MERGE commit ----------------------------
# On `pull_request`, actions/checkout leaves HEAD at GitHub's synthetic merge
# commit, whose message carries no waiver. The step must read the contributor's
# tip instead — the bug both reviewers caught in round 2.
reset_pr
tip "change

Docs-impact: $D1 — none, claimed symbols untouched"
pr_tip="$(git rev-parse HEAD)"
git checkout -q main
git merge -q --no-ff -m "Merge $pr_tip into main" pr
ack_commit="$pr_tip" expect "waiver is read from the PR tip, not the merge commit" \
  ok "$D1" "" "" "acknowledged for $D1"
unset ack_commit || true
expect "reading the merge commit instead finds no waiver" fail "$D1" "" "" "did not change"
git checkout -q main; git reset -q --hard HEAD~1

# --- the named commit is the one consulted --------------------------------
reset_pr; tip "change

Docs-impact: $D1 — some genuine reason"
ack_commit="$(git rev-parse HEAD)" expect "tip waiver applies" ok "$D1" "" "" "acknowledged for $D1"
unset ack_commit || true

# --- the set contract: a waiver names exactly the untouched impacted docs --
# #685. Each case below PASSES on the pre-fix tree; each asserts the counter
# that names the predicate, so a mutation that removes one guard changes one
# named count rather than merely flipping an exit status.
reset_pr; tip "change

Docs-impact: $D2 — a document this change does not impact at all"
expect "waiver for a non-impacted document is irrelevant" fail "$D1" "" "" "irrelevant=1"

reset_pr; tip "change

Docs-impact: $D1 — reason one
Docs-impact: $D1 — reason two, contradicting the first"
expect "two waivers for one document are ambiguous" fail "$D1" "" "" "duplicate=1"

# --- the reserved `none` token --------------------------------------------
reset_pr; tip "tests only

Docs-impact: none — adds a test and changes no claimed surface"
expect "none is accepted when nothing needs a waiver" ok "" "" ""

reset_pr; tip "change

Docs-impact: none — claimed nothing needs a waiver, wrongly"
expect "none is refused when a document does need a waiver" fail "$D1" "" "" \
  "These do:"

# `none` beside a real waiver: every document IS waived, so `missing` is zero
# and only the reserved token's own truth check can refuse this.
reset_pr; tip "change

Docs-impact: none — nothing needs a waiver
Docs-impact: $D1 — except this one, apparently"
expect "none is refused while another document is waived" fail "$D1" "" "" "These do:"

# --- a subject line is never a waiver -------------------------------------
# `%B` puts the subject at column zero, so it parses on the pull-request arm;
# the squash formatter prefixes every constituent subject with "* ", so the push
# arm sees nothing. Skipping line one on every commit is what closes that gap.
reset_pr; tip "Docs-impact: $D1 — written as the subject line"
expect "a waiver in the subject line is not a waiver" fail "$D1" "" "" "did not change"

# --- an intermediate line is refused as such, never parsed ----------------
# The #694 shape: a malformed line in a commit that is not the tip. It must be
# refused for being in the wrong commit, not reported as a grammar error — the
# grammar error is what the push arm reported, after publication.
reset_pr
tip "an earlier commit

Docs-impact: none (tests only)"
tip "the real change

Docs-impact: $D1 — a perfectly good waiver on the tip"
expect "a malformed line in an intermediate commit is refused as non-tip" \
  fail "$D1" "" "" "non_tip=1"

# --- nothing impacted is not an excuse to skip the parse ------------------
# The early return at scripts/docs_impact.sh:107 used to sit BEFORE this block,
# so on a diff impacting nothing not one line was ever read and a malformed line
# rode to `main` unchallenged. Deleting it is what makes this case reachable.
reset_pr; tip "tests only

Docs-impact: none (tests only)"
expect "a malformed line is refused even when nothing is impacted" fail "" "" "" "needs"

reset_pr; tip "tests only, and silent about it"
expect "a tip with no Docs-impact line at all is refused" fail "" "" "" \
  "carries no Docs-impact line"

# --- the gate is not disabled by deleting the manifest --------------------
# Terra+Sol: gate.sh used to call this only when docs/manifest.yaml existed at
# HEAD, so a commit could delete the manifest, change any claimed surface, and
# skip the check. That guard is gone; assert the caller has no such condition.
# Scope to the docs-impact STEP: step 1/7 (the corpus verifier) legitimately
# guards on a manifest existing, and grepping the whole file would confuse the
# two — a false pass here is worse than no check.
gate_step="$(sed -n '/==> 2\/7 docs-impact/,/^echo "==> 3\//p' "$repo_root/scripts/gate.sh")"
if [ -z "$gate_step" ]; then
  fail "could not locate the docs-impact step in gate.sh — renumbered?"
elif printf '%s' "$gate_step" | grep -qE '^\s*if .*(manifest\.yaml|-f docs/)'; then
  fail "gate.sh conditions the docs-impact call on a file test"
else
  pass "gate.sh calls docs-impact unconditionally"
fi

# --- the CI backstop covers direct pushes, not only pull requests ---------
if grep -qE "^\s+if: github.event_name == 'pull_request'\s*$" \
     <(sed -n '/name: Docs impact on claimed surfaces/,/^\s*run:/p' \
         "$repo_root/.github/workflows/docs.yml"); then
  fail "docs.yml docs-impact step is pull_request-only — a direct push skips it"
else
  pass "docs.yml docs-impact step also runs on push"
fi

# --- test_browser_version_only_docs_impact ---------------------------------
# A version-only bump to an app manifest is dropped from the changed set; any
# other line — an added option, or an option DELETED, which adds no line at all
# — keeps the manifest in it. Judged per app manifest, Casa's and the second
# app's alike. The block is lifted from the script by its markers.
version_block="$(sed -n '/^# BEGIN version-only manifests$/,/^# END version-only manifests$/p' \
                   "$repo_root/scripts/docs_impact.sh")"
if [ -z "$version_block" ]; then
  fail "version-only block markers not found in scripts/docs_impact.sh"
else
  git init -q "$work/vrepo"
  ( cd "$work/vrepo"
    git config user.email harness; git config user.name harness
    mkdir -p casa casa_browser
    printf 'version: "1.0.0"\noptions:\n  a: 1\n  b: 2\nschema:\n  a: int\n  b: int\n' > casa/config.yaml
    cp casa/config.yaml casa_browser/config.yaml
    git add -A; git commit -q -m base; git branch -M main )
  version_only_changed() {  # version_only_changed <manifest edit (sed expr)> <app>...
    local expr="$1"; shift
    ( set -euo pipefail
      cd "$work/vrepo"
      git checkout -q main; git checkout -q -B "v$RANDOM"
      for app in "$@"; do sed -i "$expr" "$app/config.yaml"; done
      git commit -q -am change
      base=main
      changed="$(git diff --name-only "$base"...HEAD)"
      eval "$version_block"
      printf '%s\n' "$changed" | sed '/^$/d' | sort | tr '\n' ' ' )
  }
  bump='s/^version: .*/version: "1.0.1"/'
  drop_b='/^  b: /d'
  add_c='s/^options:$/options:\n  c: 3/'
  got="$(version_only_changed "$bump" casa_browser)"
  [ "$got" = "" ] && pass "browser version-only bump is exempted" \
    || fail "browser version-only bump is exempted" "changed: '$got'"
  got="$(version_only_changed "$bump" casa)"
  [ "$got" = "" ] && pass "casa version-only bump is exempted" \
    || fail "casa version-only bump is exempted" "changed: '$got'"
  got="$(version_only_changed "$drop_b" casa_browser)"
  [ "$got" = "casa_browser/config.yaml " ] && pass "browser option deletion is still caught" \
    || fail "browser option deletion is still caught" "changed: '$got'"
  got="$(version_only_changed "$add_c" casa_browser)"
  [ "$got" = "casa_browser/config.yaml " ] && pass "browser option addition is still caught" \
    || fail "browser option addition is still caught" "changed: '$got'"
  got="$(version_only_changed "$drop_b" casa)"
  [ "$got" = "casa/config.yaml " ] && pass "casa option deletion is still caught" \
    || fail "casa option deletion is still caught" "changed: '$got'"
  # one app's version-only bump never hides the other app's real change
  got="$( cd "$work/vrepo"; git checkout -q main; git checkout -q -B mixed
          sed -i "$bump" casa/config.yaml; sed -i "$drop_b" casa_browser/config.yaml
          git commit -q -am mixed
          base=main; changed="$(git diff --name-only "$base"...HEAD)"
          eval "$version_block"; printf '%s\n' "$changed" | sed '/^$/d' | tr '\n' ' ' )"
  [ "$got" = "casa_browser/config.yaml " ] && pass "manifests are judged one by one" \
    || fail "manifests are judged one by one" "changed: '$got'"
fi

echo
[ "$fails" -eq 0 ] && { echo "docs-impact gate: all checks passed"; exit 0; }
echo "docs-impact gate: $fails check(s) failed"; exit 1
