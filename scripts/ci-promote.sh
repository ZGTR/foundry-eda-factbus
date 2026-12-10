#!/usr/bin/env bash
# ci-promote.sh: the CircleCI `promote` job (land once, cloud release path, owner 10 December 2026).
#
# A cloud session cannot push `main` or a release tag (its git proxy refuses both), so it only TRIGGERS
# this job (scripts/request_release.sh). The job runs on a `develop` pipeline, holds the push credential
# and runs this repository's own scripts/promote.sh UNCHANGED, so every guard holds: fast-forward only,
# the commit must already be on develop, a green receipt (or a fresh scripts/release-checks.sh run), the
# daily slot and its hard cap of three, and the urgent, owner-approved and incident rules.
#
# Inputs (pipeline parameters, set by request_release.sh):
#   RELEASE_SHA         full 40-character commit already on develop
#   RELEASE_MODE        dry-run | daily | owner-approved | incident | urgent
#   RELEASE_REASON      required for owner-approved, incident and urgent
#   RELEASE_URGENT_APP  amal | thurayya (urgent only)
# Credential (CircleCI context `land-once-promote-<repo>`, never in the repository):
#   PROMOTE_DEPLOY_KEY_B64   base64 of an ed25519 GitHub deploy key with write access to this repository.
#   Not needed for dry-run. Optional in the same context: RELEASE_URGENT_EMAIL, RELEASE_ALERT_SMTP_URL,
#   RELEASE_ALERT_FROM (release_budget.py's notice settings; an urgent claim refuses without them).
#
# Exit codes are promote.sh's: 0 promoted, already there or a dry run; 1 the checks failed; 2 refused.
set -euo pipefail
sha=${RELEASE_SHA:-}
mode=${RELEASE_MODE:-}
reason=${RELEASE_REASON:-}
app=${RELEASE_URGENT_APP:-}
say() { echo "[ci-promote] $*"; }
die() { echo "[ci-promote] REFUSED: $*" >&2; exit 2; }

[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die "release_sha must be a full lowercase 40-character commit sha (got '${sha}')."
case "$mode" in
  dry-run|daily) ;;
  owner-approved|incident) [[ "$reason" =~ [^[:space:]] ]] || die "mode $mode needs release_reason." ;;
  urgent)
    [[ "$reason" =~ [^[:space:]] ]] || die "mode urgent needs release_reason."
    [[ "$app" =~ ^(amal|thurayya)$ ]] || die "mode urgent needs release_urgent_app amal or thurayya." ;;
  *) die "release_mode must be dry-run, daily, owner-approved, incident or urgent (got '${mode}')." ;;
esac
# The scripts that run are develop's own: the pipeline must be a develop pipeline.
[ "${CIRCLE_BRANCH:-develop}" = develop ] || die "the promote job runs only on a develop pipeline (got ${CIRCLE_BRANCH})."
[ -f scripts/promote.sh ] || die "scripts/promote.sh is missing."
if [ "$mode" = owner-approved ] && ! grep -q -- '--owner-approved' scripts/promote.sh; then
  die "this repository's promote.sh has no --owner-approved path; use daily, urgent or incident."
fi
# Escapes and approvals come only from the parameters above, never from the job environment.
unset PROMOTE_UNCHECKED RELEASE_INCIDENT RELEASE_URGENT_APP RELEASE_URGENT_REASON LAND_ONCE_ALLOW RELEASE_FULL

if [ "$mode" != dry-run ]; then
  [ -n "${PROMOTE_DEPLOY_KEY_B64:-}" ] || die "PROMOTE_DEPLOY_KEY_B64 is not set: the CircleCI context \
land-once-promote-$(basename "$(git rev-parse --show-toplevel)") holds no deploy key yet (a one-time \
owner step: the land-once promote key setup)."
  key="$HOME/.ssh/land_once_promote"
  mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"
  printf '%s' "$PROMOTE_DEPLOY_KEY_B64" | base64 -d > "$key"
  chmod 600 "$key"
  trap 'rm -f "$key"' EXIT
  ssh-keygen -y -f "$key" >/dev/null || die "PROMOTE_DEPLOY_KEY_B64 is not a readable private key."
  # GitHub's published ed25519 host key (docs.github.com, "GitHub's SSH key fingerprints"), pinned.
  echo 'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl' >> "$HOME/.ssh/known_hosts"
  export GIT_SSH_COMMAND="ssh -F /dev/null -i $key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$HOME/.ssh/known_hosts"
  unset PROMOTE_DEPLOY_KEY_B64
fi
url=$(git remote get-url origin)
case "$url" in
  https://github.com/*) git remote set-url origin "git@github.com:${url#https://github.com/}" ;;
esac
git config user.name "land-once promote (CircleCI)"
git config user.email "land-once-promote@users.noreply.github.com"
export USER="circleci-promote-${CIRCLE_BUILD_NUM:-local}"   # recorded as "by" on the release tag
[ "$(git rev-parse --is-shallow-repository)" = false ] || git fetch -q --unshallow --no-tags origin

args=("$sha")
case "$mode" in
  dry-run) ;;
  daily) args+=(--apply) ;;
  owner-approved) args+=(--apply --owner-approved "$reason") ;;
  incident) args+=(--apply); export RELEASE_INCIDENT="$reason" ;;
  urgent) args+=(--apply); export RELEASE_URGENT_APP="$app" RELEASE_URGENT_REASON="$reason" ;;
esac
say "mode $mode: bash scripts/promote.sh ${args[*]}"
set +e; bash scripts/promote.sh "${args[@]}"; code=$?; set -e
rel=$(git ls-remote --heads origin main master | sed 's#.*refs/heads/##' | head -1)
live=$(git ls-remote origin "refs/heads/$rel" | cut -f1)
tags=$(git ls-remote --tags origin "refs/tags/release/$(date -u +%F).*" | grep -v '\^{}' | sed 's#.*refs/tags/##' | tr '\n' ' ' || true)
say "result: exit $code; origin $rel = $live; today's release tags: ${tags:-none}"
out=${PROMOTE_SUMMARY_DIR:-/tmp/promote}
mkdir -p "$out"
python3 - "$out/summary.json" "$sha" "$mode" "$code" "$rel" "$live" "$tags" <<'PY'
import json, sys
path, sha, mode, code, rel, live, tags = sys.argv[1:]
json.dump({"sha": sha, "mode": mode, "exit": int(code), "release_branch": rel, "release_tip": live,
           "promoted": live == sha, "release_tags_today": tags.split()}, open(path, "w"), indent=2)
PY
exit "$code"
