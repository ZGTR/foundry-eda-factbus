#!/usr/bin/env python3
"""Daily release budget: one release a day per repository.

Policy (owner, 2026-12-01):
  * One release a day per repository (UTC day). A release is one source commit; every build and
    deploy of that commit (iOS, Android, every brand, retries) is the same release.
  * An absolutely urgent fix for Amal or Thurayya may take a second or third slot. Each urgent slot
    emails the owner BEFORE the slot is taken; if the email fails, nothing is claimed.
  * Never more than three releases a day.

Ledger: annotated git tags on the remote, ``release/<YYYY-MM-DD>.<n>``, n = 1, 2, 3 in claim order.
The remote is the shared truth for every agent and machine, and a tag name can only be created once,
so two agents racing for the same slot cannot both win.

  release-budget status                    # today's releases and what is left
  release-budget claim --sha <rev>         # take today's slot for <rev> (reuses an existing claim)
  release-budget claim --sha <rev> --urgent amal --reason "checkout crash"   # slot 2-3, emails the owner
  release-budget claim --sha <rev> --owner-approved "recorded reason"  # slot 2-3, explicit owner approval
  release-budget check --sha HEAD [--app amal]   # CI gate: <rev> must hold a valid claim
  release-budget ready [--wait]            # release train: go/skip (active work is reported, never waited on)

Exit codes: 0 ok / release now, 1 refused, 2 usage or environment error, 3 wait (ready), 4 nothing
worth releasing (ready).

Urgent notice settings come from the environment, or from the file named by
$RELEASE_BUDGET_ENV_FILE (default ~/.config/release-budget.env, KEY=value lines):
  RELEASE_URGENT_EMAIL    recipient of urgent-release notices (required for an urgent claim)
  RELEASE_ALERT_SMTP_URL  smtps://user:password@host:465 or smtp://user:password@host:587 (STARTTLS)
  RELEASE_ALERT_FROM      sender address (default: the SMTP user)
"""
import argparse
import json
import os
import re
import smtplib
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote, urlparse

DAILY_LIMIT = 1
URGENT_LIMIT = 3
URGENT_APPS = ("amal", "thurayya")
TAG_PREFIX = "release/"
TAG_RE = re.compile(r"^release/(\d{4}-\d{2}-\d{2})\.(\d+)$")
HIGH_VALUE_RE = re.compile(r"^(feat|fix|perf|revert)(\(.+\))?!?:", re.I)
RECORD, FIELD = "@@release-budget-record@@", "@@release-budget-field@@"
DEFAULT_ENV_FILE = Path.home() / ".config" / "release-budget.env"


class Refused(Exception):
    """The policy says no. Exit 1."""


# ---------------------------------------------------------------- pure policy (unit tested)

def utc_day(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")


def decide(entries, sha, urgent_app=None, reason=None, tree=None, *, owner_approved=None):
    """What a claim of ``sha`` gets on a day that already holds ``entries`` (dicts with n, sha, tree).

    The same commit, or another commit with the same tree (same bytes), reuses its claim.
    Returns {"action": "reuse"|"claim", "n": int, "notify": bool}; raises Refused."""
    for entry in entries:
        if entry["sha"] == sha or (tree and entry.get("tree") == tree):
            return {"action": "reuse", "n": entry["n"], "notify": False}
    if owner_approved is not None and (urgent_app or not owner_approved.strip()):
        raise Refused("An owner-approved release needs a reason and cannot also be urgent.")
    taken = len(entries)
    if taken >= URGENT_LIMIT:
        raise Refused(f"{taken} releases already today; the hard cap is {URGENT_LIMIT}. Wait for tomorrow (UTC).")
    if taken < DAILY_LIMIT or owner_approved:
        return {"action": "claim", "n": taken + 1, "notify": False}
    if not urgent_app:
        raise Refused(
            f"Today's release slot is used ({', '.join(e['tag'] for e in entries)}). The next release is "
            "tomorrow (UTC). Only an absolutely urgent Amal or Thurayya fix may take another slot: "
            "--urgent amal|thurayya --reason '<why it cannot wait>'.")
    if urgent_app not in URGENT_APPS:
        raise Refused(f"Urgent slots are for {' and '.join(URGENT_APPS)} only, not {urgent_app}.")
    if not (reason or "").strip():
        raise Refused("An urgent release needs --reason.")
    return {"action": "claim", "n": taken + 1, "notify": True}


def validate(entries, sha, app=None, tree=None):
    """CI gate: is ``sha`` a valid claim? ``entries`` are every release tag (any day). A commit with the
    same tree as a claimed one is covered (a merge or squash of the claimed develop tip onto main).
    Raises Refused."""
    mine = [e for e in entries if e["sha"] == sha or (tree and e.get("tree") == tree)]
    if not mine:
        raise Refused(f"{sha[:12]} has no release claim (no release/<day>.<n> tag points at it). "
                      "Claim it first: release-budget claim --sha <sha>.")
    problems = []
    for entry in sorted(mine, key=lambda e: (e["day"], e["n"])):
        same_day = sorted((e for e in entries if e["day"] == entry["day"]), key=lambda e: e["n"])
        position = [e["tag"] for e in same_day].index(entry["tag"]) + 1
        if position > URGENT_LIMIT:
            problems.append(f"{entry['tag']} is release {position} on {entry['day']}; the cap is {URGENT_LIMIT}")
            continue
        if position > DAILY_LIMIT:
            meta = entry.get("meta") or {}
            if meta.get("owner_approved") is True and (meta.get("reason") or "").strip():
                return entry
            if not meta.get("urgent") or meta.get("app") not in URGENT_APPS or not meta.get("reason"):
                problems.append(f"{entry['tag']} is an extra release without a valid urgent record")
                continue
            if not meta.get("notified"):
                problems.append(f"{entry['tag']} is urgent but records no owner notice")
                continue
            if app and meta["app"] != app:
                problems.append(f"{entry['tag']} is an urgent {meta['app']} release; it cannot ship {app}")
                continue
        return entry
    raise Refused("; ".join(problems))


def classify(subjects):
    """Split pending commit subjects into high-value and other."""
    high = [s for s in subjects if HIGH_VALUE_RE.match(s)]
    return high, [s for s in subjects if s not in high]


def train_decision(high_value, active, now, cutoff_hour):
    """release | skip. Active work on develop no longer holds the train (owner, 2026-12-07).

    Agents land on develop all day, so a quiet window never came and the train sat until the cutoff, then raced
    the tip with a long release run. Receipts are per tree: the train freezes a sha, tests it and promotes exactly
    it (promote.sh with no sha picks the newest green develop commit), so later landings cannot void it.
    `active` is still reported, for information only.
    """
    if not high_value:
        return "skip"
    return "release"


# ---------------------------------------------------------------- git / remote

def git(repo, *args, check=True):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def resolve(repo, rev):
    return git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").stdout.strip()


def tree_of(repo, sha):
    return git(repo, "rev-parse", f"{sha}^{{tree}}").stdout.strip()


def tag_already_exists(stderr):
    """True when a tag push was rejected only because the tag is already on the remote (a lost race).

    Anything else (HTTP 403, "Forbidden", "permission denied", a network error) is a refused push."""
    return "already exists" in (stderr or "")


def push_tag(repo, remote, tag):
    """Publish a local annotated tag: git push, or the GitHub API when the push is refused
    (scripts/release_publish.py, owner decision D1(b), 8 December 2026). Returns None when published,
    "race" when the tag was taken first, else the error text (git's own stderr included)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.dont_write_bytecode = True  # no scripts/__pycache__: the release build refuses a dirty tree
    from release_publish import Failed, Publisher, Race

    publisher = Publisher(remote, runner=_publish_runner, cwd=str(repo))
    try:
        publisher.tag(tag)
    except Race:
        return "race"
    except Failed as failure:
        return str(failure)
    for line in publisher.log:
        print(f"[release-budget] {line}", file=sys.stderr)
    return None


def _publish_runner(args, input=None, cwd=None):
    """release_publish's runner; git calls go through git() so tests can replace it."""
    from release_publish import Result
    if args[0] == "git":
        if input is None:
            done = git(cwd, *args[1:], check=False)
            return Result(done.returncode, done.stdout, done.stderr)
    done = subprocess.run(args, input=input, capture_output=True, text=True, cwd=cwd)
    return Result(done.returncode, done.stdout, done.stderr)


def fetch_tags(repo, remote):
    git(repo, "fetch", "--quiet", "--force", remote, f"+refs/tags/{TAG_PREFIX}*:refs/tags/{TAG_PREFIX}*")


def read_entries(repo, day=None):
    pattern = f"refs/tags/{TAG_PREFIX}{day + '.' if day else ''}*"
    out = git(repo, "for-each-ref", pattern,
              f"--format={RECORD}%(refname:strip=2){FIELD}%(*objectname){FIELD}%(objectname){FIELD}%(*tree){FIELD}%(tree){FIELD}%(contents)").stdout
    entries = []
    for record in out.split(RECORD):
        if not record.strip():
            continue
        name, peeled, own, peeled_tree, own_tree, contents = (record.split(FIELD) + [""] * 5)[:6]
        match = TAG_RE.match(name)
        if not match:
            continue
        meta = {}
        for line in contents.splitlines():
            if line.startswith("release-budget: "):
                try:
                    meta = json.loads(line[len("release-budget: "):])
                except json.JSONDecodeError:
                    meta = {}
        entries.append({"tag": name, "day": match.group(1), "n": int(match.group(2)),
                        "sha": peeled or own, "tree": (peeled_tree or own_tree).strip(), "meta": meta})
    return sorted(entries, key=lambda e: (e["day"], e["n"]))


# ---------------------------------------------------------------- owner notice

def load_env(environ=os.environ):
    values = {}
    path = Path(environ.get("RELEASE_BUDGET_ENV_FILE") or DEFAULT_ENV_FILE).expanduser()
    if path.is_file():
        for line in path.read_text().splitlines():
            key, sep, value = line.removeprefix("export ").partition("=")
            if sep and not key.strip().startswith("#"):
                values[key.strip()] = value.strip().strip("\"'")
    values.update({k: v for k, v in environ.items() if k.startswith("RELEASE_")})
    return values


def send_notice(settings, subject, body):
    to = settings.get("RELEASE_URGENT_EMAIL")
    url = settings.get("RELEASE_ALERT_SMTP_URL")
    if not to or not url:
        raise Refused("An urgent release must email the owner first, and no notice channel is set "
                      "(RELEASE_URGENT_EMAIL and RELEASE_ALERT_SMTP_URL). Nothing was claimed.")
    parsed = urlparse(url)
    user, password = unquote(parsed.username or ""), unquote(parsed.password or "")
    message = EmailMessage()
    message["From"] = settings.get("RELEASE_ALERT_FROM") or user
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    try:
        if parsed.scheme == "smtps":
            server = smtplib.SMTP_SSL(parsed.hostname, parsed.port or 465, timeout=30)
        else:
            server = smtplib.SMTP(parsed.hostname, parsed.port or 587, timeout=30)
            server.starttls()
        with server:
            if user:
                server.login(user, password)
            server.send_message(message)
    except (OSError, smtplib.SMTPException) as error:
        raise Refused(f"Could not email the owner ({type(error).__name__}); nothing was claimed.") from None


# ---------------------------------------------------------------- commands

def cmd_status(args):
    fetch_tags(args.repo, args.remote)
    day = args.day or utc_day()
    entries = read_entries(args.repo, day)
    left_normal = max(0, DAILY_LIMIT - len(entries))
    left_urgent = max(0, URGENT_LIMIT - max(len(entries), DAILY_LIMIT))
    print(json.dumps({"day": day, "releases": [{k: e[k] for k in ("tag", "sha", "meta")} for e in entries],
                      "normalLeft": left_normal, "urgentLeft": left_urgent}, indent=2))
    return 0


def cmd_claim(args):
    sha = resolve(args.repo, args.sha)
    settings = load_env()
    for attempt in range(3):
        fetch_tags(args.repo, args.remote)
        day = utc_day()
        entries = read_entries(args.repo, day)
        verdict = decide(entries, sha, args.urgent, args.reason, tree_of(args.repo, sha),
                         owner_approved=args.owner_approved)
        tag = f"{TAG_PREFIX}{day}.{verdict['n']}"
        if verdict["action"] == "reuse":
            print(json.dumps({"tag": tag, "sha": sha, "claimed": False, "reused": True}))
            return 0
        meta = {"sha": sha, "urgent": verdict["notify"], "by": os.environ.get("USER") or "ci"}
        if verdict["notify"]:
            meta.update(app=args.urgent, reason=args.reason.strip())
        if args.owner_approved:
            meta.update(owner_approved=True, reason=args.owner_approved.strip())
        if args.dry_run:
            print(json.dumps({"tag": tag, "sha": sha, "wouldClaim": True, "wouldEmail": verdict["notify"]}))
            return 0
        if verdict["notify"]:
            repo_name = Path(git(args.repo, "rev-parse", "--show-toplevel").stdout.strip()).name
            send_notice(settings, f"[urgent release {verdict['n']}/{URGENT_LIMIT}] {args.urgent} {repo_name} {day}",
                        f"An urgent {args.urgent} release is taking slot {verdict['n']} of {URGENT_LIMIT} "
                        f"on {day} (UTC) in {repo_name}.\n\nCommit: {sha}\nTag: {tag}\nReason: {args.reason.strip()}\n"
                        f"Earlier today: {', '.join(e['tag'] + ' ' + e['sha'][:12] for e in entries)}\n")
            meta["notified"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        git(args.repo, "tag", "-a", tag, sha, "-m", f"Release {tag}\n\nrelease-budget: {json.dumps(meta, sort_keys=True)}")
        error = push_tag(args.repo, args.remote, tag)
        if error is None:
            print(json.dumps({"tag": tag, "sha": sha, "claimed": True, "urgent": verdict["notify"]}))
            return 0
        git(args.repo, "tag", "-d", tag, check=False)
        if error != "race":
            raise Refused(f"Could not push {tag}: the remote refused the push (not a lost race). "
                          f"{error[-800:] or '(nothing)'}")
        if verdict["notify"]:
            raise Refused(f"Lost the race for {tag} after emailing the owner; re-run to claim the next slot.")
        time.sleep(2)
    raise Refused("Could not claim a slot after three attempts (another agent kept taking it).")


def cmd_check(args):
    sha = resolve(args.repo, args.sha)
    fetch_tags(args.repo, args.remote)
    entry = validate(read_entries(args.repo), sha, args.app, tree_of(args.repo, sha))
    print(json.dumps({"ok": True, "tag": entry["tag"], "sha": sha}))
    return 0


def gh_json(repo, *args):
    result = subprocess.run(["gh", *args], cwd=repo, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {result.stderr.strip()[:300]}")
    return json.loads(result.stdout or "[]")


def readiness(args, now):
    git(args.repo, "fetch", "--quiet", "--prune", args.remote)
    source, target = f"{args.remote}/{args.source}", f"{args.remote}/{args.target}"
    subjects = git(args.repo, "log", "--no-merges", "--format=%s", f"{target}..{source}").stdout.splitlines()
    labelled = []
    if not args.no_github:
        for pr in gh_json(args.repo, "pr", "list", "--state", "merged", "--base", args.source, "--limit", "50",
                          "--json", "title,labels,mergedAt"):
            if any(l["name"] == "release:high-value" for l in pr.get("labels", [])):
                labelled.append(pr["title"])
    high, other = classify(subjects)
    high += [t for t in labelled if t in subjects and t not in high]
    window = now - timedelta(minutes=args.quiet_minutes)
    active = []
    refs = git(args.repo, "for-each-ref", f"refs/remotes/{args.remote}", "--format=%(refname:strip=3)%00%(committerdate:iso-strict)").stdout
    for line in refs.splitlines():
        name, _, stamp = line.partition("\0")
        if name in (args.source, args.target, "HEAD", *args.ignore_branch) or name.startswith("release"):
            continue
        if datetime.fromisoformat(stamp) >= window:
            active.append(f"branch {name}")
    if not args.no_github:
        for pr in gh_json(args.repo, "pr", "list", "--state", "open", "--base", args.source, "--limit", "100",
                          "--json", "number,title,isDraft,updatedAt"):
            if not pr["isDraft"] and datetime.fromisoformat(pr["updatedAt"].replace("Z", "+00:00")) >= window:
                active.append(f"PR #{pr['number']} {pr['title']}")
    decision = train_decision(high, active, now, args.cutoff_hour)
    return {"decision": decision, "pending": len(subjects), "highValue": high, "active": sorted(set(active)),
            "cutoffUtc": f"{args.cutoff_hour:02d}:00", "at": now.isoformat(timespec="seconds")}


def cmd_ready(args):
    while True:
        now = datetime.now(timezone.utc)
        report = readiness(args, now)
        print(json.dumps(report, indent=2), flush=True)
        if report["decision"] != "wait" or not args.wait:
            return {"release": 0, "wait": 3, "skip": 4}[report["decision"]]
        time.sleep(args.poll_minutes * 60)



# ------------------------------------------------- incident releases (owner, 6 December 2026)
#
# "All major issues should be granted release slots immediately, even outside the limit."
# A production incident (sign-in, checkout, a crash, data loss) takes a release slot NOW,
# whatever today's count or cap. The reason is recorded on the tag, the owner is emailed
# (best effort: an incident fix never waits on mail), and `check` accepts the tag on any
# position. Use it only for a live user-facing breakage.
#
#   release-budget incident --sha <rev> --reason "web sign-in broken on Amal and Thurayya"


def incident_entry_is_valid(entry):
    meta = entry.get("meta") or {}
    return bool(meta.get("incident")) and bool(str(meta.get("reason") or "").strip())


_validate_without_incidents = validate


def validate(entries, sha, app=None, tree=None):  # noqa: F811  (wraps the daily policy)
    """An incident claim is valid on any position; everything else follows the daily policy."""
    for entry in entries:
        if (
            entry["sha"] == sha or (tree and entry.get("tree") == tree)
        ) and incident_entry_is_valid(entry):
            return entry
    return _validate_without_incidents(entries, sha, app, tree)


def cmd_incident(args):
    reason = (args.reason or "").strip()
    if not reason:
        raise Refused("An incident release needs --reason naming the live breakage.")
    sha = resolve(args.repo, args.sha)
    tree = tree_of(args.repo, sha)
    for _attempt in range(5):
        fetch_tags(args.repo, args.remote)
        day = utc_day()
        entries = read_entries(args.repo, day)
        for entry in entries:
            if entry["sha"] == sha or entry.get("tree") == tree:
                print(
                    json.dumps({"tag": entry["tag"], "sha": sha, "claimed": False, "reused": True})
                )
                return 0
        n = max((entry["n"] for entry in entries), default=0) + 1
        tag = f"{TAG_PREFIX}{day}.{n}"
        meta = {
            "sha": sha,
            "incident": True,
            "reason": reason,
            "urgent": False,
            "by": os.environ.get("USER") or "ci",
        }
        if args.dry_run:
            print(json.dumps({"tag": tag, "sha": sha, "wouldClaim": True, "incident": True}))
            return 0
        git(
            args.repo,
            "tag",
            "-a",
            tag,
            sha,
            "-m",
            f"Release {tag} (incident)\n\nrelease-budget: {json.dumps(meta, sort_keys=True)}",
        )
        error = push_tag(args.repo, args.remote, tag)
        if error is None:
            earlier = ", ".join(e["tag"] + " " + e["sha"][:12] for e in entries)
            repo_name = Path(git(args.repo, "rev-parse", "--show-toplevel").stdout.strip()).name
            try:
                send_notice(
                    load_env(),
                    f"[INCIDENT release] {repo_name} {tag}",
                    f"An incident release took {tag} in {repo_name} (release {n} on {day} UTC; "
                    f"incident releases ignore the daily cap).\n\nCommit: {sha}\nReason: {reason}\n"
                    f"Earlier today: {earlier or 'none'}\n",
                )
                emailed = True
            except Refused as error:
                emailed = False
                print(
                    f"[release-budget] WARNING: the owner was NOT emailed about {tag}: {error}",
                    file=sys.stderr,
                )
            print(
                json.dumps(
                    {"tag": tag, "sha": sha, "claimed": True, "incident": True, "emailed": emailed}
                )
            )
            return 0
        git(args.repo, "tag", "-d", tag, check=False)
        if error != "race":  # a refusal is not a race: retrying cannot help
            raise Refused(f"Could not push {tag}: the remote refused the push (not a lost race). "
                          f"{error[-800:] or '(nothing)'}")
        time.sleep(2)
    raise Refused("Could not claim an incident slot after five attempts: each tag was taken first.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--remote", default="origin")
    sub = parser.add_subparsers(dest="command", required=True)
    incident = sub.add_parser(
        "incident", help="take a release slot now for a live incident, ignoring the daily cap"
    )
    incident.add_argument("--sha", required=True)
    incident.add_argument("--reason", required=True)
    incident.add_argument("--dry-run", action="store_true")
    status = sub.add_parser("status")
    status.add_argument("--day")
    claim = sub.add_parser("claim")
    claim.add_argument("--sha", required=True)
    claim.add_argument("--urgent", choices=URGENT_APPS)
    claim.add_argument("--reason")
    claim.add_argument("--owner-approved", metavar="REASON",
                       help="the owner explicitly approved an extra same-day release; recorded on the tag")
    claim.add_argument("--dry-run", action="store_true")
    check = sub.add_parser("check")
    check.add_argument("--sha", default="HEAD")
    check.add_argument("--app", help="the app this build ships (an urgent slot must match it)")
    ready = sub.add_parser("ready")
    ready.add_argument("--source", default="develop")
    ready.add_argument("--target", default="main")
    ready.add_argument("--quiet-minutes", type=int, default=int(os.environ.get("RELEASE_TRAIN_QUIET_MINUTES", 120)))
    ready.add_argument("--cutoff-hour", type=int, default=int(os.environ.get("RELEASE_TRAIN_CUTOFF_UTC", 18)))
    ready.add_argument("--wait", action="store_true", help="poll until the decision is release or skip")
    ready.add_argument("--poll-minutes", type=int, default=20)
    ready.add_argument("--ignore-branch", action="append", default=["receipts", "gh-pages"],
                       help="bookkeeping branches whose pushes are not feature work")
    ready.add_argument("--no-github", action="store_true", help="skip gh (CI without a GitHub token)")
    args = parser.parse_args(argv)
    try:
        return {"status": cmd_status, "claim": cmd_claim, "incident": cmd_incident, "check": cmd_check, "ready": cmd_ready}[args.command](args)
    except Refused as refusal:
        print(f"release-budget: REFUSED: {refusal}", file=sys.stderr)
        return 1
    except RuntimeError as error:
        print(f"release-budget: ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
