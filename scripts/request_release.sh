#!/usr/bin/env bash
# request_release.sh: the cloud release path (land once, owner 10 December 2026).
#
# Triggers this repository's CircleCI `promote` workflow on `develop` and follows it to the end. The job
# (scripts/ci-promote.sh) holds the push credential and runs scripts/promote.sh unchanged; this script
# only asks. Works from any Claude cloud session (the proxy injects the CircleCI credential) or any machine
# with CIRCLECI_TOKEN set.
#
#   bash scripts/request_release.sh <sha> [daily]                    # today's slot (the default)
#   bash scripts/request_release.sh <sha> dry-run                    # promote.sh dry run, nothing moves
#   bash scripts/request_release.sh <sha> owner-approved "<reason>"  # explicit same-day owner approval
#   bash scripts/request_release.sh <sha> incident "<live breakage>" # past the daily cap
#   bash scripts/request_release.sh <sha> urgent "<reason>" amal|thurayya
#
# Prove first, then request: a commit whose tree already has a green receipt (scripts/release-candidate.sh)
# is promoted at once; otherwise the job runs scripts/release-checks.sh first.
# Prints the workflow link, then the final state, the release branch tip and today's release tags.
# Exit 0 the workflow succeeded, 1 it failed or was canceled, 2 refused before triggering, 3 timed out.
# REQUEST_RELEASE_NO_WAIT=1 returns after printing the link. REQUEST_RELEASE_TIMEOUT (seconds, 5400).
set -euo pipefail
usage() { sed -n '9,13p' "$0" | sed 's/^# *//' >&2; exit 2; }
[ "$#" -ge 1 ] && [ "$#" -le 4 ] || usage
sha_in=$1; mode=${2:-daily}; reason=${3:-}; app=${4:-}
case "$mode" in
  dry-run|daily) [ -z "$reason" ] || usage ;;
  owner-approved|incident) [[ "$reason" =~ [^[:space:]] ]] || { echo "[request-release] $mode needs a reason" >&2; exit 2; } ;;
  urgent) [[ "$reason" =~ [^[:space:]] && "$app" =~ ^(amal|thurayya)$ ]] || { echo "[request-release] urgent needs a reason and amal|thurayya" >&2; exit 2; } ;;
  *) usage ;;
esac
cd "$(git rev-parse --show-toplevel)"
git fetch -q --no-tags origin "+refs/heads/develop:refs/remotes/origin/develop"
sha=$(git rev-parse --verify "$sha_in^{commit}" 2>/dev/null) || { echo "[request-release] unknown commit $sha_in" >&2; exit 2; }
git merge-base --is-ancestor "$sha" origin/develop || {
  echo "[request-release] REFUSED: ${sha:0:12} is not on origin/develop: only a develop commit is promoted." >&2; exit 2; }
slug=${REQUEST_RELEASE_SLUG:-gh/$(git remote get-url origin | sed -E 's#\.git/?$##; s#/$##' | awk -F'[/:]' '{print $(NF-1)"/"$NF}')}
api=${CIRCLECI_API:-https://circleci.com/api/v2}
# In a Claude cloud session the egress proxy replaces this header with the real credential.
token=${CIRCLECI_TOKEN:-${CIRCLE_TOKEN:-proxy-injected}}
call() { curl -fsS -H "Circle-Token: $token" -H 'Content-Type: application/json' "$@"; }
# /pipeline/run is CircleCI's current trigger. The older POST /project/<slug>/pipeline answers 403 "Permission denied"
# to a personal token that may start pipelines here (seen 21 December 2026). It needs the id of the repository's own
# pipeline definition: the one whose config comes from the GitHub OAuth project (others are one-off app pipelines).
definition=$(call "$api/project/$slug" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])' 2>/dev/null \
  | { read -r project && call "$api/projects/$project/pipeline-definitions"; } | python3 -c 'import json,sys
ids = [d["id"] for d in json.load(sys.stdin)["items"] if d["config_source"]["provider"] == "github_oauth"]
sys.exit(1) if len(ids) != 1 else print(ids[0])' 2>/dev/null) || {
  echo "[request-release] CircleCI did not name one pipeline for $slug (is the project followed, and the token valid?)" >&2; exit 2; }
body=$(python3 -c 'import json,sys
sha, mode, reason, app, definition = sys.argv[1:]
develop = {"branch": "develop"}
print(json.dumps({"definition_id": definition, "config": develop, "checkout": develop, "parameters": {
    "release_sha": sha, "release_mode": mode, "release_reason": reason, "release_urgent_app": app}}))' \
  "$sha" "$mode" "$reason" "$app" "$definition")
pipeline=$(call -X POST "$api/project/$slug/pipeline/run" -d "$body") || {
  echo "[request-release] CircleCI refused the trigger for $slug (is the project followed, and the token valid?)" >&2; exit 2; }
read -r pid number < <(printf '%s' "$pipeline" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["id"], d["number"])')
echo "[request-release] $slug pipeline $number: ${sha:0:12} mode $mode"
deadline=$(( $(date +%s) + ${REQUEST_RELEASE_TIMEOUT:-5400} ))
wf=""
while [ -z "$wf" ]; do
  # Right after the trigger CircleCI can answer 404 for the new pipeline's workflows: retry.
  wf=$({ call "$api/pipeline/$pid/workflow" 2>/dev/null || echo '{}'; } | python3 -c 'import json,sys
items = [w for w in json.load(sys.stdin).get("items", []) if w["name"] == "promote"]
print(items[0]["id"] if items else "")')
  if [ -z "$wf" ]; then
    state=$({ call "$api/pipeline/$pid" 2>/dev/null || echo '{"state": "pending"}'; } \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["state"], json.dumps(d.get("errors", [])))')
    case "$state" in errored*) echo "[request-release] pipeline $number errored: $state" >&2; exit 1 ;; esac
    [ "$(date +%s)" -lt "$deadline" ] || { echo "[request-release] no promote workflow started in time" >&2; exit 3; }
    sleep "${REQUEST_RELEASE_POLL:-5}"
  fi
done
echo "[request-release] workflow: https://app.circleci.com/pipelines/$slug/$number/workflows/$wf"
[ "${REQUEST_RELEASE_NO_WAIT:-}" != 1 ] || exit 0
while :; do
  status=$({ call "$api/workflow/$wf" 2>/dev/null || echo '{"status": "unreachable"}'; } \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')
  case "$status" in running|on_hold|queued|unreachable) ;; *) break ;; esac
  [ "$(date +%s)" -lt "$deadline" ] || { echo "[request-release] still $status after the timeout; follow the link above" >&2; exit 3; }
  sleep "${REQUEST_RELEASE_POLL:-15}"
done
rel=$(git ls-remote --heads origin main master | sed 's#.*refs/heads/##' | head -1)
tip=$(git ls-remote origin "refs/heads/$rel" | cut -f1)
tags=$(git ls-remote --tags origin "refs/tags/release/$(date -u +%F).*" | grep -v '\^{}' | sed 's#.*refs/tags/##' | tr '\n' ' ' || true)
echo "[request-release] final: $status; origin $rel = ${tip:0:12}$([ "$tip" = "$sha" ] && echo ' (the requested commit)'); today's release tags: ${tags:-none}"
[ "$status" = success ] || exit 1
