"""scripts/promote.sh against real throwaway repos: a bare origin plus clones.

Run: python3 scripts/test_promote.py (or pytest). Every push, refusal and receipt is git's own behaviour.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "promote.sh"
RECEIPT_REF = "refs/archive/release-receipts"
LEGACY_RECEIPT_REF = "refs/heads/receipts"
ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_NOSYSTEM": "1"}
ENV.pop("PROMOTE_UNCHECKED", None)


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True, check=True).stdout.strip()


def promote(cwd, *args, **env):
    return subprocess.run(["bash", str(SCRIPT), *args], cwd=cwd, env={**ENV, **env}, capture_output=True, text=True)


class Promote(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="promote-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.origin = self.root / "origin.git"
        git(self.root, "init", "-q", "--bare", "-b", "develop", str(self.origin))
        self.a = self.root / "a"
        git(self.root, "clone", "-q", str(self.origin), str(self.a))
        (self.a / "f.txt").write_text("one\n")
        git(self.a, "add", ".")
        git(self.a, "commit", "-q", "-m", "one")
        git(self.a, "push", "-q", "origin", "HEAD:refs/heads/develop", "HEAD:refs/heads/main")
        self.b = self.root / "b"
        git(self.root, "clone", "-q", str(self.origin), str(self.b))
        self.marker = self.root / "checks-ran"

    def land(self, files):
        git(self.a, "fetch", "-q", "origin")
        git(self.a, "checkout", "-q", "-B", "work", "origin/develop")
        for name, text in files.items():
            path = self.a / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(self.a, "add", ".")
        git(self.a, "commit", "-q", "-m", "change")
        git(self.a, "push", "-q", "origin", "HEAD:refs/heads/develop")
        return git(self.a, "rev-parse", "HEAD")

    def checks(self, code):
        return f'echo ran >> "{self.marker}"\nexit {code}\n'

    def main(self):
        return git(self.a, "ls-remote", "origin", "refs/heads/main").split()[0]

    def seed_legacy_receipt(self, sha):
        tree = git(self.a, "rev-parse", f"{sha}^{{tree}}")
        writer = self.root / "legacy-writer"
        git(self.root, "init", "-q", str(writer))
        receipt = writer / "release" / f"{tree}.json"
        receipt.parent.mkdir()
        receipt.write_text('{"exit": 0}\n')
        git(writer, "add", ".")
        git(writer, "commit", "-q", "-m", "legacy receipt")
        git(writer, "push", "-q", str(self.origin), f"HEAD:{LEGACY_RECEIPT_REF}")
        return git(writer, "rev-parse", "HEAD")

    def test_a_red_live_smoke_exits_3_after_the_branch_moved(self):
        git(self.a, "commit", "-q", "--allow-empty", "-m", "bookkeeping")
        git(self.a, "push", "-q", "origin", "HEAD:refs/heads/develop")
        (self.b / "scripts").mkdir(exist_ok=True)
        (self.b / "scripts" / "smoke-live.mjs").write_text("console.log('FAIL  app  https://x');process.exit(1)\n")
        r = promote(self.b, "--apply")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("LIVE SMOKE FAILED", r.stderr)
        self.assertEqual(self.main(), git(self.a, "rev-parse", "HEAD"))

    def test_live_smoke_can_be_switched_off(self):
        git(self.a, "commit", "-q", "--allow-empty", "-m", "bookkeeping")
        git(self.a, "push", "-q", "origin", "HEAD:refs/heads/develop")
        (self.b / "scripts").mkdir(exist_ok=True)
        (self.b / "scripts" / "smoke-live.mjs").write_text("process.exit(1)\n")
        r = promote(self.b, "--apply", PROMOTE_SMOKE="off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_same_tree_promotes_without_checks(self):
        git(self.a, "commit", "-q", "--allow-empty", "-m", "bookkeeping")
        git(self.a, "push", "-q", "origin", "HEAD:refs/heads/develop")
        r = promote(self.b, "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.main(), git(self.a, "rev-parse", "HEAD"))

    def test_no_release_checks_refuses_and_unchecked_is_recorded(self):
        before = self.main()
        sha = self.land({"f.txt": "two\n"})
        r = promote(self.b, "--apply")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no scripts/release-checks.sh", r.stderr)
        self.assertEqual(self.main(), before)
        r = promote(self.b, "--apply", PROMOTE_UNCHECKED="docs-only hotfix")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.main(), sha)
        tree = git(self.a, "rev-parse", f"{sha}^{{tree}}")
        git(self.a, "fetch", "-q", "origin", RECEIPT_REF)
        self.assertIn("docs-only hotfix", git(self.a, "show", f"FETCH_HEAD:release/{tree}.json"))
        self.assertEqual(git(self.a, "ls-remote", "origin", LEGACY_RECEIPT_REF), "")

    def test_red_checks_block_and_record_nothing(self):
        before = self.main()
        self.land({"f.txt": "two\n", "scripts/release-checks.sh": self.checks(1)})
        r = promote(self.b, "--apply")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.main(), before)
        self.assertTrue(self.marker.exists(), "the checks really ran")
        self.assertEqual(git(self.a, "ls-remote", "origin", RECEIPT_REF), "")

    def refuse_receipt_pushes(self):
        """The origin refuses refs/archive/* the way the 2026-12-08 cloud git proxy did (HTTP 403)."""
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text('#!/bin/sh\nwhile read old new ref; do case "$ref" in refs/archive/*)\n'
                        '  echo "The requested URL returned error: 403 Forbidden" >&2; exit 1;; esac; done\n')
        hook.chmod(0o755)

    def test_a_refused_receipt_push_fails_the_step_and_shows_the_error(self):
        before = self.main()
        sha = self.land({"f.txt": "two\n", "scripts/release-checks.sh": self.checks(0)})
        self.refuse_receipt_pushes()
        for args in ((sha, "--check"), (sha, "--apply")):
            r = promote(self.b, *args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertNotIn("recorded.", r.stdout)
            self.assertIn("could not publish", r.stderr)
            self.assertIn("403 Forbidden", r.stderr)
            self.assertIn("NOT recorded", r.stderr)
        self.assertEqual(self.main(), before, "an unrecorded receipt does not promote")
        self.assertEqual(git(self.a, "ls-remote", "origin", RECEIPT_REF), "")

    def test_a_refused_unchecked_receipt_push_fails_too(self):
        before = self.main()
        self.land({"f.txt": "two\n"})
        self.refuse_receipt_pushes()
        r = promote(self.b, "--apply", PROMOTE_UNCHECKED="docs-only hotfix")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("403 Forbidden", r.stderr)
        self.assertEqual(self.main(), before)

    def test_a_receipt_from_one_clone_lets_another_promote_without_rerunning(self):
        sha = self.land({"f.txt": "two\n", "scripts/release-checks.sh": self.checks(0)})
        r = promote(self.a, sha, "--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.marker.read_text().count("ran"), 1)
        r = promote(self.b, sha)  # dry run sees the receipt
        self.assertIn("receipt release/", r.stdout)
        r = promote(self.b, sha, "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.marker.read_text().count("ran"), 1, "the receipt was trusted, no second run")
        self.assertEqual(self.main(), sha)

    def test_no_sha_promotes_the_newest_green_commit_when_the_tip_moved_on(self):
        green = self.land({"f.txt": "two\n", "scripts/release-checks.sh": self.checks(0)})
        self.assertEqual(promote(self.a, green, "--check").returncode, 0)
        self.land({"f.txt": "three\n"})
        tip = self.land({"f.txt": "four\n"})
        preview = promote(self.b)
        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
        self.assertIn(f"newest green develop commit: {green}, 2 commit(s) behind the tip {tip[:12]}", preview.stdout)
        r = promote(self.b, "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.marker.read_text().count("ran"), 1, "the receipt was trusted, no run on the tip")
        self.assertEqual(self.main(), green)

    def test_no_green_commit_names_the_tip_to_test(self):
        tip = self.land({"f.txt": "two\n", "scripts/release-checks.sh": self.checks(0)})
        r = promote(self.b)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("newest green", r.stdout)
        self.assertIn(f"bash scripts/promote.sh {tip} --apply", r.stdout)

    def test_apply_runs_missing_checks_then_promotes(self):
        sha = self.land({"f.txt": "two\n", "scripts/release-checks.sh": self.checks(0)})
        r = promote(self.b, "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.main(), sha)
        self.assertEqual([p for p in self.root.iterdir() if p.name.startswith(".release-")], [], "worktree removed")

    def test_first_write_preserves_legacy_history_without_needing_the_branch(self):
        first = self.land({"f.txt": "two\n", "scripts/release-checks.sh": self.checks(0)})
        legacy_tip = self.seed_legacy_receipt(first)
        preview = promote(self.b, first)
        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
        self.assertIn("receipt release/", preview.stdout)

        second = self.land({"f.txt": "three\n"})
        written = promote(self.a, second, "--check")
        self.assertEqual(written.returncode, 0, written.stdout + written.stderr)
        self.assertEqual(git(self.origin, "rev-parse", f"{RECEIPT_REF}^"), legacy_tip)
        git(self.a, "push", "-q", "origin", f":{LEGACY_RECEIPT_REF}")
        for sha in (first, second):
            preview = promote(self.b, sha)
            self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
            self.assertIn("receipt release/", preview.stdout)

    def test_a_cached_receipt_does_not_survive_remote_ref_removal(self):
        sha = self.land({"f.txt": "two\n", "scripts/release-checks.sh": self.checks(0)})
        self.seed_legacy_receipt(sha)
        self.assertIn("receipt release/", promote(self.b, sha).stdout)
        git(self.a, "push", "-q", "origin", f":{LEGACY_RECEIPT_REF}")
        preview = promote(self.b, sha)
        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
        self.assertIn("no receipt for tree", preview.stdout)

    def test_second_release_of_the_day_is_refused_by_the_budget(self):
        first = self.land({"f.txt": "two\n"})
        self.assertEqual(promote(self.b, "--apply", PROMOTE_UNCHECKED="x").returncode, 0)
        self.assertIn("refs/tags/release/", git(self.a, "ls-remote", "--tags", "origin"))
        self.land({"f.txt": "three\n"})
        r = promote(self.b, "--apply", PROMOTE_UNCHECKED="x")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("slot is used", r.stderr)
        self.assertEqual(self.main(), first, "main did not move")

    def test_refuses_a_commit_not_on_develop(self):
        git(self.a, "checkout", "-q", "-b", "side")
        (self.a / "f.txt").write_text("side\n")
        git(self.a, "commit", "-q", "-am", "side")
        r = promote(self.a, git(self.a, "rev-parse", "HEAD"), "--apply", PROMOTE_UNCHECKED="x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not on develop", r.stderr)


if __name__ == "__main__":
    unittest.main()
