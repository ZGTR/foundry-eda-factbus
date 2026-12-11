#!/usr/bin/env bash
# promote.sh: move the release branch (main or master) to a commit already on `develop`, by
# fast-forward, and only when that commit's TREE passed this repository's release checks.
# Land-once flow (AGENTS.md, "Land once"): every change lands once, by PR into `develop`; the release
# branch is a pointer that only this script moves. Releases are OWNER-TRIGGERED (decision D4 = d): run it only when the owner says release.
#
#   bash scripts/promote.sh [<rev>]             dry run: what would move, and whether a receipt exists
#   With no <rev>: the newest develop commit (first-parent, since the release branch) whose tree already has a
#   green receipt, else the develop tip, resolved once at the start so the commit tested is the commit promoted.
#   bash scripts/promote.sh [<rev>] --check     run the release checks on <rev> and record a receipt
#                                               (scripts/release-candidate.sh is the everyday way to do this)
#   bash scripts/promote.sh [<rev>] --apply     promote; runs the checks first if no green receipt exists
#   bash scripts/promote.sh [<rev>] --apply --owner-approved "<reason>"   an extra same-day slot the owner approved
#   RELEASE_INCIDENT="<live breakage>" bash scripts/promote.sh <rev> --apply   a slot now, past the daily cap
#
# Receipts are scoped (scripts/release-checks.sh): "full", or "changed" since a base commit. A changed
# receipt licenses a promotion only while its base is on the release branch (the run covered every change
# the release branch lacks); RELEASE_FULL=1 makes the checks full.
#
# Pushes go through scripts/release_publish.py: git push, or the GitHub API when the push is refused.
#
# The release checks are `scripts/release-checks.sh` AT THAT COMMIT, run in a fresh worktree next to
# this checkout (so sibling checkouts resolve as they do here). A green run is recorded as
# release/<tree>.json under refs/archive/release-receipts. Legacy receipts remain readable.
# A tree identical to the release branch's needs no checks. A repository without release-checks.sh
# refuses; PROMOTE_UNCHECKED="<reason>" promotes anyway and records the reason in the receipt.
#
# Daily release budget: --apply claims today's release slot first (see the block before the push).
# Exit 0 promoted, checked, already there, or a dry run; 1 the checks failed; 2 refused.
set -euo pipefail
rev=""; mode=dry; approved=()
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) mode=apply ;;
    --check) mode=check ;;
    --owner-approved)
      [ -n "${2:-}" ] || { echo "[promote] --owner-approved needs the reason for the explicit owner approval." >&2; exit 2; }
      approved=(--owner-approved "$2"); shift ;;
    -*) echo "unknown flag $1" >&2; exit 2 ;;
    *) rev="$1" ;;
  esac
  shift
done
if [ ${#approved[@]} -gt 0 ] && [ "$mode" != apply ]; then
  echo "[promote] --owner-approved requires --apply." >&2; exit 2
fi
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
publish="$here/release_publish.py"
rel=$(git ls-remote --heads origin main master | sed 's#.*refs/heads/##' | head -1)
[ -n "$rel" ] || { echo "[promote] no main or master on origin" >&2; exit 2; }
git fetch -q --no-tags origin "+refs/heads/develop:refs/remotes/origin/develop" "+refs/heads/$rel:refs/remotes/origin/$rel"
sha=$(git rev-parse --verify "${rev:-origin/develop}^{commit}")
cur=$(git rev-parse "origin/$rel")
tree=$(git rev-parse "$sha^{tree}")
receipt="release/$tree.json"

receipt_ref=refs/archive/release-receipts
receipt_tracking_ref=refs/archive/origin/release-receipts
legacy_ref=refs/heads/receipts
legacy_tracking_ref=refs/remotes/origin/receipts

fetch_receipt_tip() {
  git fetch -q --no-tags --no-write-fetch-head origin "+$1:$2" 2>/dev/null &&
    git rev-parse --verify "$2^{commit}"
}

receipt_tips=()
load_receipt_tips() { # fetch each receipt ref once per run (a removed remote ref is not trusted from cache)
  local pair tip
  receipt_tips=()
  for pair in "$receipt_ref:$receipt_tracking_ref" "$legacy_ref:$legacy_tracking_ref"; do
    tip=$(fetch_receipt_tip "${pair%:*}" "${pair#*:}") && receipt_tips+=("$tip")
  done
  return 0
}

receipt_ok() { # receipt_ok <json>: does this receipt license moving $rel from $cur?
  local verdict
  verdict=$(python3 -c 'import json, sys
r = json.loads(sys.stdin.read() or "{}")
if str(r.get("unchecked") or "").strip(): print("ok")
elif r.get("exit") != 0: print("no")
elif r.get("scope", "full") == "full": print("ok")
elif r.get("scope") == "changed" and r.get("base"): print("base " + r["base"])
else: print("no")' <<<"$1" 2>/dev/null) || return 1
  case "$verdict" in
    ok) return 0 ;;
    base\ *) git merge-base --is-ancestor "${verdict#base }" "$cur" 2>/dev/null && return 0
      echo "[promote] a receipt is scoped to changes since ${verdict:5:12}, which is not on $rel: it does not cover every change $rel lacks." >&2
      return 1 ;;
    *) return 1 ;;
  esac
}

has_receipt() { # has_receipt [<tree>]: a receipt on the remote licenses the tree (default: the target's)
  local t="${1:-$tree}" tip body
  for tip in ${receipt_tips[@]+"${receipt_tips[@]}"}; do
    body=$(git cat-file -p "$tip:release/$t.json" 2>/dev/null) || continue
    receipt_ok "$body" && return 0
  done
  return 1
}

record() { # Add a receipt, preserving existing history and retrying one concurrent update.
  local body="$1" i blob parent previous idx newtree commit published out code error=""
  for i in 1 2; do
    previous=$(fetch_receipt_tip "$receipt_ref" "$receipt_tracking_ref") || previous=""
    parent="$previous"
    if [ -z "$parent" ]; then
      parent=$(fetch_receipt_tip "$legacy_ref" "$legacy_tracking_ref") || parent=""
    fi
    blob=$(printf '%s\n' "$body" | git hash-object -w --stdin)
    idx=$(mktemp); rm -f "$idx"
    if [ -n "$parent" ]; then GIT_INDEX_FILE=$idx git read-tree "$parent"; fi
    GIT_INDEX_FILE=$idx git update-index --add --cacheinfo "100644,$blob,$receipt"
    newtree=$(GIT_INDEX_FILE=$idx git write-tree); rm -f "$idx"
    commit=$(git -c user.name="${GIT_AUTHOR_NAME:-promote}" -c user.email="${GIT_AUTHOR_EMAIL:-promote@localhost}" \
      commit-tree "$newtree" ${parent:+-p "$parent"} -m "release receipt ${tree:0:12}")
    set +e; out=$(python3 "$publish" ref --ref "$receipt_ref" --commit "$commit" --lease "$previous" 2>&1); code=$?; set -e
    if [ "$code" = 0 ]; then
      commit=$(python3 -c 'import json, sys; print(json.loads(sys.stdin.read().splitlines()[-1])["sha"])' <<<"$out")
      if published=$(fetch_receipt_tip "$receipt_ref" "$receipt_tracking_ref") &&
        git merge-base --is-ancestor "$commit" "$published" &&
        git cat-file -p "$published:$receipt" >/dev/null 2>&1; then
        return 0
      fi
      error="published $commit, but the read-back of $receipt_ref does not hold it"
    else
      error="$out"
      [ "$code" = 3 ] || break  # a refusal is not a race: retrying cannot help
    fi
  done
  echo "[promote] could not publish $receipt to $receipt_ref:" >&2
  printf '%s\n' "$error" | sed 's/^/[promote]   /' >&2
  return 2
}

run_checks() { # called as `run_checks || exit $?`, where set -e is off: every failure must return explicitly
  if ! git cat-file -e "$sha:scripts/release-checks.sh" 2>/dev/null; then
    if [ -n "${PROMOTE_UNCHECKED:-}" ]; then
      echo "[promote] no scripts/release-checks.sh; PROMOTE_UNCHECKED: $PROMOTE_UNCHECKED"
      record "$(printf '{"tree": "%s", "commit": "%s", "unchecked": "%s", "at": "%s"}' "$tree" "$sha" "${PROMOTE_UNCHECKED//\"/\'}" "$(date -u +%FT%TZ)")" || return $?
      return 0; fi
    echo "[promote] REFUSED: ${sha:0:12} has no scripts/release-checks.sh, so nothing can say its tree is green." >&2
    echo "[promote] Land one by PR into develop (this repository's full checks), or set PROMOTE_UNCHECKED=\"<reason>\"." >&2
    return 2; fi
  local top wt code scope scope_file
  top=$(git rev-parse --show-toplevel)
  # PROMOTE_WORKTREE (release-candidate.sh): a fixed directory that is reused when it already holds
  # this commit, so a rerun resumes with its environment, and kept after a red run.
  wt="${PROMOTE_WORKTREE:-$(dirname "$top")/.release-$(basename "$top")-${tree:0:12}}"
  if [ -n "${PROMOTE_WORKTREE:-}" ] && [ "$(git -C "$wt" rev-parse HEAD 2>/dev/null)" = "$sha" ]; then
    echo "[promote] resuming in $wt"
  else
    rm -rf "$wt"; git worktree prune
    git worktree add -q --detach "$wt" "$sha"
  fi
  echo "[promote] running scripts/release-checks.sh on ${sha:0:12} in $wt (tests scoped to changes since ${cur:0:12})"
  scope_file=$(mktemp)  # outside the worktree: the release build refuses a dirty tree
  # env -u PROMOTE_WORKTREE: the checks run this repository's own promote tests, whose promote.sh would
  # otherwise take this directory as its worktree, delete it and check out a fixture repository in it.
  set +e; (cd "$wt" && env -u PROMOTE_WORKTREE RELEASE_BASE="$cur" RELEASE_SCOPE_FILE="$scope_file" bash scripts/release-checks.sh); code=$?; set -e
  scope=$(cat "$scope_file" 2>/dev/null); rm -f "$scope_file"; [ -n "$scope" ] || scope='{"scope": "full"}'
  if [ "$code" != 0 ] && [ -n "${PROMOTE_WORKTREE:-}" ]; then echo "[promote] worktree kept for a rerun: $wt" >&2
  else git worktree remove --force "$wt" || true; fi
  if [ "$code" != 0 ]; then echo "[promote] release checks FAILED (exit $code) on ${sha:0:12}: not promoted." >&2
    echo "[promote] fix it on develop, or test and promote an earlier commit: bash scripts/promote.sh <sha> --apply" >&2; return 1; fi
  scope=$(python3 -c 'import json, sys; r = json.loads(sys.argv[1]); print(json.dumps({"scope": r.get("scope", "full"), "base": r.get("base")})[1:-1])' "$scope")
  record "$(printf '{"tree": "%s", "commit": "%s", "exit": 0, "checks": "scripts/release-checks.sh", %s, "at": "%s"}' "$tree" "$sha" "$scope" "$(date -u +%FT%TZ)")" || {
    echo "[promote] release checks green on ${sha:0:12}, but receipt $receipt was NOT recorded." >&2; return 2; }
  echo "[promote] release checks green; receipt $receipt recorded ($scope)."
}

load_receipt_tips
if [ "$mode" = check ]; then
  if has_receipt; then echo "[promote] receipt $receipt already licenses ${sha:0:12}: reused, nothing to run."; exit 0; fi
  run_checks; exit $?
fi
# No <rev>: promote the newest commit on develop's first-parent line since $rel whose tree already has a
# receipt that licenses it. Agents land on develop all day and a release run takes long, so a run on the
# tip was stale before it finished. Receipts are per tree, so a proven commit stays promotable however far
# develop moves. With none green, the tip frozen above is the target.
if [ -z "$rev" ] && git merge-base --is-ancestor "$cur" "$sha"; then
  behind=0
  for c in $(git rev-list --first-parent "$cur..$sha"); do
    if has_receipt "$(git rev-parse "$c^{tree}")" 2>/dev/null; then
      if [ "$c" != "$sha" ]; then
        echo "[promote] newest green develop commit: $c, $behind commit(s) behind the tip ${sha:0:12} (no receipt yet). Pass a sha to choose another."
        sha=$c; tree=$(git rev-parse "$sha^{tree}"); receipt="release/$tree.json"
      fi
      break
    fi
    behind=$((behind + 1))
  done
fi
if [ "$sha" = "$cur" ]; then echo "[promote] $rel is already at ${sha:0:12}."; exit 0; fi
if ! git merge-base --is-ancestor "$sha" origin/develop; then
  echo "[promote] REFUSED: ${sha:0:12} is not on develop. Only commits that landed on develop are promoted." >&2; exit 2; fi
if ! git merge-base --is-ancestor "$cur" "$sha"; then
  echo "[promote] REFUSED: $rel has $(git rev-list --count "$sha..$cur") commit(s) that ${sha:0:12} lacks: not a fast-forward." >&2
  echo "[promote] Reconcile once: a PR into develop that merges origin/$rel, then promote." >&2; exit 2; fi
echo "[promote] $rel: ${cur:0:12} -> ${sha:0:12} (fast-forward, $(git rev-list --count "$cur..$sha") commit(s))"
if [ "$tree" = "$(git rev-parse "$cur^{tree}")" ]; then echo "[promote] same tree as $rel: no checks needed."
elif has_receipt; then echo "[promote] receipt $receipt found on the remote."
elif [ "$mode" = apply ]; then run_checks || exit $?
else echo "[promote] no receipt for tree ${tree:0:12} yet: --apply will run scripts/release-checks.sh first."
  echo "[promote] to prove it without releasing: bash scripts/release-candidate.sh $sha"
  echo "[promote] to test and promote exactly this commit: bash scripts/promote.sh $sha --apply"; fi
if [ "$mode" != apply ]; then echo "[promote] dry run. Re-run with --apply to push."; exit 0; fi
# Daily release budget (owner, 2026-12-01): the release branch moves at most once a UTC day. Claim the
# slot (tag release/<day>.<n>, scripts/release_budget.py) BEFORE the push; CI deploy jobs re-check it.
# Slots 2-3: RELEASE_URGENT_APP=amal|thurayya RELEASE_URGENT_REASON="<why>" (emails the owner first).
budget="$here/release_budget.py"
[ -f "$budget" ] || { echo "[promote] REFUSED: $budget is missing; every release claims the daily budget." >&2; exit 2; }
urgent=(); [ -z "${RELEASE_URGENT_APP:-}" ] || urgent=(--urgent "$RELEASE_URGENT_APP" --reason "${RELEASE_URGENT_REASON:-}")
# Incident (owner, 6 Dec 2026): RELEASE_INCIDENT="<live breakage>" takes a slot NOW, past the daily cap,
# records the reason on the tag and emails the owner (best effort). For live user-facing breakage only.
verb=(claim); [ -z "${RELEASE_INCIDENT:-}" ] || { verb=(incident --reason "$RELEASE_INCIDENT"); urgent=(); approved=(); }
claim=$(python3 "$budget" --repo . "${verb[@]}" --sha "$sha" ${urgent[@]+"${urgent[@]}"} ${approved[@]+"${approved[@]}"}) || {
  echo "[promote] REFUSED by the daily release budget (python3 $budget status)." >&2; exit 2; }
echo "[promote] release slot: $claim"
python3 "$publish" ff --branch "$rel" --sha "$sha" || {
  echo "[promote] REFUSED: origin $rel did not move (above). The slot $claim is claimed for ${sha:0:12}; a rerun reuses it." >&2; exit 2; }
live=$(git ls-remote origin "refs/heads/$rel" | cut -f1)
[ "$live" = "$sha" ] || { echo "[promote] read-back mismatch: origin $rel is $live" >&2; exit 2; }
echo "[promote] done: origin $rel = $sha."
# After the release (owner, 2026-12-04): every app in products/apps.json must answer on its live URL
# (scripts/smoke-live.mjs waits for the deploy). The branch has already moved, so a red smoke cannot undo it:
# exit 3 tells the release train and the person running it that production is broken. PROMOTE_SMOKE=off skips it.
smoke="$(git rev-parse --show-toplevel)/scripts/smoke-live.mjs"
if [ "${PROMOTE_SMOKE:-on}" = off ]; then echo "[promote] live smoke skipped (PROMOTE_SMOKE=off)."
elif [ ! -f "$smoke" ]; then echo "[promote] no scripts/smoke-live.mjs in this checkout: no live smoke."
elif node "$smoke"; then echo "[promote] live smoke passed."
else echo "[promote] LIVE SMOKE FAILED: origin $rel moved to ${sha:0:12}, but production is not healthy (output above)." >&2; exit 3; fi
