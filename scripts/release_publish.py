#!/usr/bin/env python3
"""Publish a release ref: `git push` first, the GitHub REST API when the push is refused.

Some sessions reach the remote through a git proxy that answers HTTP 403 to every push of a tag, a
`refs/archive/*` ref or the release branch, while `gh api` (the same account) may still write them.
Each write below tries `git push`. Only an AUTHORIZATION refusal (403, "permission denied", ...)
falls back to the API; any other failure is reported with git's own error, never retried blindly.

  release_publish.py tag --tag release/<day>.<n>       push a local annotated tag
  release_publish.py ff --branch main --sha <sha>      fast-forward a branch (never forced)
  release_publish.py ref --ref <ref> --commit <sha> [--lease <old sha>]
                                                       publish a commit (a receipt) to a ref

Exit 0 published (prints JSON: how, sha); 3 the ref was taken first (a tag that already exists,
a non-fast-forward, a moved lease): a race the caller may retry; 1 refused or failed (error shown).
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
from dataclasses import dataclass

_AUTH = re.compile(
    r"\b403\b|forbidden|permission denied|permission to .* denied|not permitted|"
    r"access denied|authentication failed|could not read username",
    re.IGNORECASE,
)
_RACE = re.compile(
    r"already exists|non-fast-forward|fetch first|stale info|not a fast.forward|"
    r"reference already exists|update is not a fast forward",
    re.IGNORECASE,
)
_REMOTE = re.compile(r"[:/]([^/:\s]+)/([^/\s]+?)(?:\.git)?/?$")


class Race(Exception):
    """Someone else wrote the ref first. Exit 3."""


class Failed(Exception):
    """The write was refused for a reason other than a race. Exit 1."""


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str


def run(args: list[str], input: str | None = None, cwd: str | None = None) -> Result:
    proc = subprocess.run(args, input=input, capture_output=True, text=True, cwd=cwd)
    return Result(proc.returncode, proc.stdout, proc.stderr)


def is_auth_refusal(stderr: str) -> bool:
    return bool(_AUTH.search(stderr or "")) and not _RACE.search(stderr or "")


def owner_repo(url: str) -> str:
    """owner/repo from a remote URL (https, ssh or a proxy path ending in /owner/repo)."""
    match = _REMOTE.search(url.strip())
    if not match:
        raise Failed(f"cannot tell owner/repo from the remote URL {url!r}")
    return f"{match.group(1)}/{match.group(2)}"


class Publisher:
    def __init__(self, remote: str = "origin", runner=run, cwd: str | None = None):
        self.remote, self.runner, self.cwd = remote, runner, cwd
        self.log: list[str] = []

    # ------------------------------------------------------------ plumbing
    def git(self, *args: str, check: bool = True) -> Result:
        result = self.runner(["git", *args], cwd=self.cwd)
        if check and result.returncode:
            raise Failed(f"git {' '.join(args)}: {result.stderr.strip()}")
        return result

    def api(self, method: str, path: str, body: dict | None = None) -> dict:
        result = self.runner(
            [
                "gh",
                "api",
                "-X",
                method,
                f"repos/{self.repo}/{path}",
                *(["--input", "-"] if body is not None else []),
            ],
            input=json.dumps(body) if body is not None else None,
            cwd=self.cwd,
        )
        if result.returncode:
            text = f"{result.stdout}\n{result.stderr}".strip()
            if "422" in text and _RACE.search(text):
                raise Race(f"gh api {method} {path}: {text[-400:]}")
            refused = getattr(self, "refused", "")
            raise Failed(
                (f"git push said: {refused.strip()[-600:]}\nand the GitHub API fallback failed: " if refused else "")
                + f"gh api {method} {path} failed: {text[-800:]}"
            )
        return json.loads(result.stdout or "{}")

    @property
    def repo(self) -> str:
        if not hasattr(self, "_repo"):
            self._repo = owner_repo(self.git("remote", "get-url", self.remote).stdout)
        return self._repo

    def push(self, refspec: str, *extra: str) -> str | None:
        """git push; None when it worked, else the stderr of an authorization refusal."""
        result = self.git(
            "push", "--quiet", "--no-verify", *extra, self.remote, refspec, check=False
        )
        if result.returncode == 0:
            self.log.append(f"git push {refspec}")
            return None
        if is_auth_refusal(result.stderr):
            self.refused = result.stderr
            self.log.append(
                f"git push refused ({result.stderr.strip()[-200:]}); using the GitHub API"
            )
            return result.stderr
        if _RACE.search(result.stderr):
            raise Race(f"git push {refspec}: {result.stderr.strip()}")
        raise Failed(f"git push {refspec}: {result.stderr.strip() or '(no output)'}")

    # ------------------------------------------------------------ the three writes
    def tag(self, tag: str) -> dict:
        """Publish the local annotated tag ``tag``."""
        ref = f"refs/tags/{tag}"
        if self.push(ref) is None:
            return {"how": "git", "ref": ref}
        target = self.git("rev-parse", f"{ref}^{{commit}}").stdout.strip()
        kind = self.git("cat-file", "-t", ref).stdout.strip()
        if kind == "tag":
            message = self.git("cat-file", "-p", ref).stdout.split("\n\n", 1)[1]
            obj = self.api(
                "POST",
                "git/tags",
                {"tag": tag, "message": message, "object": target, "type": "commit"},
            )["sha"]
        else:
            obj = target
        self.api("POST", "git/refs", {"ref": ref, "sha": obj})
        return {"how": "api", "ref": ref, "sha": obj}

    def fast_forward(self, branch: str, sha: str) -> dict:
        """Move ``branch`` to ``sha``; never a forced update."""
        ref = f"refs/heads/{branch}"
        if self.push(f"{sha}:{ref}") is None:
            return {"how": "git", "ref": ref, "sha": sha}
        self.api("PATCH", f"git/{ref.removeprefix('refs/')}", {"sha": sha, "force": False})
        return {"how": "api", "ref": ref, "sha": sha}

    def commit(self, ref: str, commit: str, lease: str | None) -> dict:
        """Publish ``commit`` to ``ref``, which must still be at ``lease`` (None: the ref is new).

        Through the API the commit is recreated (blobs, a tree on its parent's tree, a commit with
        the same parent and message), so the published sha differs from the local one; it is
        returned."""
        refused = self.push(f"{commit}:{ref}", f"--force-with-lease={ref}:{lease or ''}")
        if refused is None:
            return {"how": "git", "ref": ref, "sha": commit}
        parents = self.git("rev-list", "--parents", "-n", "1", commit).stdout.split()[1:]
        if parents != ([lease] if lease else []):
            raise Failed(
                f"{commit[:12]} must have exactly the lease {lease} as its parent "
                "to go through the API"
            )
        message = self.git("log", "-1", "--format=%B", commit).stdout
        if lease:
            listing = self.git(
                "diff-tree", "-r", "--no-commit-id", "--no-renames", lease, commit
            ).stdout
            changed = []
            for line in listing.splitlines():
                meta, path = line.split("\t", 1)
                _, new_mode, _, new_blob, status = meta.lstrip(":").split()
                changed.append((path, new_mode, None if status == "D" else new_blob))
        else:
            listing = self.git("ls-tree", "-r", commit).stdout
            changed = [
                (line.split("\t", 1)[1], line.split()[0], line.split()[2])
                for line in listing.splitlines()
            ]
        entries = []
        for path, mode, blob in changed:
            if blob is not None:
                raw = self.runner(["git", "cat-file", "blob", blob], cwd=self.cwd).stdout
                blob = self.api(
                    "POST",
                    "git/blobs",
                    {"content": base64.b64encode(raw.encode()).decode(), "encoding": "base64"},
                )["sha"]
            entries.append({"path": path, "mode": mode, "type": "blob", "sha": blob})
        tree_body: dict = {"tree": entries}
        if lease:
            tree_body["base_tree"] = self.git("rev-parse", f"{lease}^{{tree}}").stdout.strip()
        tree = self.api("POST", "git/trees", tree_body)["sha"]
        new = self.api(
            "POST",
            "git/commits",
            {"message": message, "tree": tree, "parents": [lease] if lease else []},
        )["sha"]
        if lease:
            self.api("PATCH", f"git/{ref.removeprefix('refs/')}", {"sha": new, "force": False})
        else:
            self.api("POST", "git/refs", {"ref": ref, "sha": new})
        return {"how": "api", "ref": ref, "sha": new}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--remote", default="origin")
    sub = parser.add_subparsers(dest="command", required=True)
    tag = sub.add_parser("tag")
    tag.add_argument("--tag", required=True)
    ff = sub.add_parser("ff")
    ff.add_argument("--branch", required=True)
    ff.add_argument("--sha", required=True)
    ref = sub.add_parser("ref")
    ref.add_argument("--ref", required=True)
    ref.add_argument("--commit", required=True)
    ref.add_argument("--lease", default="")
    args = parser.parse_args(argv)
    publisher = Publisher(args.remote)
    try:
        if args.command == "tag":
            out = publisher.tag(args.tag)
        elif args.command == "ff":
            out = publisher.fast_forward(args.branch, args.sha)
        else:
            out = publisher.commit(args.ref, args.commit, args.lease or None)
    except Race as race:
        print(f"release-publish: RACE: {race}", file=sys.stderr)
        return 3
    except Failed as failure:
        print(f"release-publish: FAILED: {failure}", file=sys.stderr)
        return 1
    for line in publisher.log:
        print(f"release-publish: {line}", file=sys.stderr)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
