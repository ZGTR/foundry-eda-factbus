#!/usr/bin/env bash
# release-candidate.sh: PROVE one frozen `develop` commit, separately from RELEASING it (owner, 8 December 2026).
#
# Agents land on `develop` all day, so a release that tests the moving tip never finishes. This command pins
# ONE commit and runs scripts/release-checks.sh on it in a throwaway worktree under the system temp
# directory. Its only output is a receipt for that tree, recorded and shared exactly as promote.sh records
# one (release/<tree>.json under refs/archive/release-receipts). It never moves the release branch, claims a
# release slot or deploys. Later, `bash scripts/promote.sh --apply` (no sha) picks the newest develop commit
# with a green receipt. Started by a person, or a session asked to; nothing schedules it.
#
#   bash scripts/release-candidate.sh            pin the origin/develop tip as it is now
#   bash scripts/release-candidate.sh <sha>      pin a chosen develop commit
#
# A rerun of the same commit reuses its receipt when one exists, else resumes in the kept worktree.
# Exit 0 green (or reused), 1 the checks failed, 2 refused.
set -euo pipefail
[ $# -le 1 ] || { echo "[candidate] one commit only" >&2; exit 2; }
case "${1:-}" in -*) echo "[candidate] unknown flag $1" >&2; exit 2 ;; esac
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
git fetch -q --no-tags origin "+refs/heads/develop:refs/remotes/origin/develop"
sha=$(git rev-parse --verify "${1:-origin/develop}^{commit}")
if ! git merge-base --is-ancestor "$sha" origin/develop; then
  echo "[candidate] ${sha:0:12} is not on origin/develop: only a develop commit can be promoted." >&2; exit 2; fi
dir="${TMPDIR:-/tmp}/release-candidate-$(basename "$(git rev-parse --show-toplevel)")-${sha:0:12}"
echo "[candidate] frozen: $sha (develop may move on; this run proves only this commit)"
PROMOTE_WORKTREE="$dir" bash "$here/promote.sh" "$sha" --check
echo "[candidate] GREEN: $sha has a release receipt. Release it when the owner says release:"
echo "  bash scripts/promote.sh $sha --apply"
