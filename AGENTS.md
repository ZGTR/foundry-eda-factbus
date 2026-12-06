# foundry-eda-factbus agent guide

## Blockers the cloud cannot clear (owner, 6 December 2026)

Every cloud session, Claude or Codex, clears its own blockers. When one needs something only the owner's computer has (a login, a device or simulator, a local credential or tool, a VPN or internal host, a signed build), do not hand it back as an owner item: attach the owner's connected machine (`list_computer_folders`, then `request_computer_folder`) or start the work in a session on that machine, fix the blocker there, and land the change as usual. Only when no machine is online, or the step needs an owner decision (spend, price, a flag turned on, an irreversible or outward action), report it, naming the blocker and what the machine must serve.

## Land once (owner, 25 November 2026)

- Every change lands once: branch from `origin/develop`, run this repository's checks, open a PR into `develop`, merge it when green, and stop. Never open a PR into `main`, never push `main`, never back-merge.
- `main` is a pointer. It moves only by `bash scripts/promote.sh <sha> --apply` (a fast-forward of a commit already on `develop`), at most once a UTC day: the daily release train (owner, 2026-12-01) waits for active work (`python3 scripts/release_budget.py ready --wait`), then promotes. `--apply` claims the day's slot (tag `release/<day>.<n>`) first; a second or third slot is only for an urgent Amal/Thurayya fix (`RELEASE_URGENT_APP=amal|thurayya RELEASE_URGENT_REASON=...`), which emails the owner first. Hard cap three. It refuses a tree without a green release receipt: it runs `scripts/release-checks.sh` (this repository's full checks) on that commit first, or reuses a receipt another machine recorded on the `receipts` branch; a repository without that file refuses until one lands (`PROMOTE_UNCHECKED="<reason>"` is the recorded escape).
- If `main` ever holds a commit `develop` lacks, land it once by a PR into `develop` that merges `origin/main` (its tree should equal `develop`'s), then promote.
- `.claude/hooks/land-once-guard.py` (Claude PreToolUse) refuses a PR into `main`, a push to it and API file writes to it; Codex follows this section. Hotfix escape: `LAND_ONCE_ALLOW="<reason>"` in the command.
- Plan: `ZGTR/mshaker-alphazed-workspace` `docs/plans/2026-11-23-land-once-branch-flow.md`.
