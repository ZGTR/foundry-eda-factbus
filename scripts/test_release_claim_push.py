"""release_budget claim: a refused tag push is not a lost race (2026-12-08).

A cloud git proxy answered every tag push with HTTP 403, and claim retried three times and blamed
"another agent". A rejected push because the tag already exists is a lost race and retries; any other
push failure stops at once and shows git's stderr."""
import json
import subprocess
import sys

sys.dont_write_bytecode = True  # the release build refuses a dirty tree
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_budget as rb  # noqa: E402

FORBIDDEN = ("remote: Permission to ZGTR/example.git denied.\n"
             "fatal: unable to access 'https://github.com/ZGTR/example/': The requested URL returned error: 403\n")


def run(*cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class ClaimPushErrors(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote, self.repo = root / "remote.git", root / "work"
        run("git", "init", "-q", "--bare", str(self.remote), cwd=root)
        run("git", "init", "-q", str(self.repo), cwd=root)
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"),
                           ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            run("git", "config", key, value, cwd=self.repo)
        run("git", "remote", "add", "origin", str(self.remote), cwd=self.repo)
        self.shas = []
        for i in range(2):
            (self.repo / "f").write_text(str(i))
            run("git", "add", "f", cwd=self.repo)
            run("git", "commit", "-q", "-m", f"c{i}", cwd=self.repo)
            self.shas.append(run("git", "rev-parse", "HEAD", cwd=self.repo))
        self.pushes, self.api_calls = [], []
        self.real_git, self.real_sleep, self.real_runner = rb.git, rb.time.sleep, rb._publish_runner
        rb.time.sleep = lambda _seconds: None

        def runner(args, input=None, cwd=None):  # never reach the real GitHub API from a test
            if args[0] == "gh":
                self.api_calls.append(args)
                from release_publish import Result
                return Result(1, "", "gh: Resource not accessible by integration (HTTP 403)")
            return self.real_runner(args, input=input, cwd=cwd)
        rb._publish_runner = runner

    def tearDown(self):
        rb.git, rb.time.sleep, rb._publish_runner = self.real_git, self.real_sleep, self.real_runner
        self.tmp.cleanup()

    def claim(self, **extra):
        args = SimpleNamespace(**{"repo": self.repo, "remote": "origin", "sha": self.shas[1], "urgent": None,
                                  "reason": None, "owner_approved": None, "dry_run": False,
                                  "recover_staged": None, "staged_peer": None, **extra})
        out = StringIO()
        with redirect_stdout(out):
            code = rb.cmd_claim(args)
        return code, json.loads(out.getvalue().strip().splitlines()[-1])

    def test_a_403_push_stops_at_once_and_names_the_push_error(self):
        def git(repo, *args, check=True):
            if args[0] == "push":
                self.pushes.append(args)
                return subprocess.CompletedProcess(["git", *args], 128, "", FORBIDDEN)
            return self.real_git(repo, *args, check=check)
        rb.git = git
        with self.assertRaises(rb.Refused) as refused:
            self.claim()
        message = str(refused.exception)
        self.assertEqual(len(self.pushes), 1, "a refused push must not be retried")
        self.assertEqual(len(self.api_calls), 1, "one GitHub API attempt (D1(b)), no retries")
        self.assertIn("error: 403", message)
        self.assertIn("refused the push", message)
        self.assertNotIn("another agent", message)
        self.assertNotIn("three attempts", message)
        self.assertEqual(run("git", "tag", "-l", "release/*", cwd=self.repo), "", "the local tag is removed")

    def test_a_tag_that_already_exists_is_a_lost_race_and_retries(self):
        day = rb.utc_day()

        def git(repo, *args, check=True):
            if args[0] == "push":
                self.pushes.append(args)
                if len(self.pushes) == 1:  # another agent takes slot 1 between our fetch and our push
                    rival = Path(self.tmp.name) / "rival"
                    run("git", "clone", "-q", str(self.remote), str(rival), cwd=self.tmp.name)
                    run("git", "fetch", "-q", str(self.repo), self.shas[0], cwd=rival)
                    run("git", "-c", "user.name=r", "-c", "user.email=r@example.invalid", "tag", "-a",
                        f"release/{day}.1", self.shas[0], "-m", "rival", cwd=rival)
                    run("git", "push", "-q", "origin", f"refs/tags/release/{day}.1", cwd=rival)
            return self.real_git(repo, *args, check=check)
        rb.git = git
        code, result = self.claim(owner_approved="race test")
        self.assertEqual(len(self.pushes), 2, "a lost race retries")
        self.assertEqual((code, result["claimed"], result["tag"]), (0, True, f"release/{day}.2"))

    def test_the_classifier(self):
        self.assertTrue(rb.tag_already_exists(" ! [rejected]  release/d.1 -> release/d.1 (already exists)\n"))
        for stderr in (FORBIDDEN, "fatal: Forbidden", "remote: permission denied", "", None):
            self.assertFalse(rb.tag_already_exists(stderr))


if __name__ == "__main__":
    unittest.main()
