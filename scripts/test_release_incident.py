"""release_budget incident releases (owner, 6 December 2026).

A live incident takes a release slot now, past the daily cap."""

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True  # the release build refuses a dirty tree
sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_budget as rb  # noqa: E402


def entry(n, sha, **meta):
    return {
        "n": n,
        "sha": sha,
        "tree": f"t-{sha}",
        "day": "d",
        "tag": f"release/d.{n}",
        "meta": meta,
    }


class ValidateAcceptsIncidents(unittest.TestCase):
    def test_an_incident_past_the_cap_is_valid(self):
        day = [
            entry(1, "a"),
            entry(2, "b"),
            entry(3, "c"),
            entry(4, "z", incident=True, reason="sign-in down"),
        ]
        self.assertEqual(rb.validate(day, "z")["tag"], "release/d.4")

    def test_an_incident_without_a_reason_is_not(self):
        with self.assertRaises(rb.Refused):
            rb.validate([entry(1, "a"), entry(2, "z", incident=True, reason=" ")], "z")

    def test_ordinary_claims_still_follow_the_daily_policy(self):
        self.assertEqual(rb.validate([entry(1, "a")], "a")["tag"], "release/d.1")
        with self.assertRaises(rb.Refused):
            rb.validate([entry(1, "a")], "nope")


def run(*args, cwd):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class IncidentCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote, self.repo = root / "remote.git", root / "work"
        run("git", "init", "-q", "--bare", str(self.remote), cwd=root)
        run("git", "init", "-q", str(self.repo), cwd=root)
        for key, value in (
            ("user.name", "t"),
            ("user.email", "t@example.invalid"),
            ("commit.gpgsign", "false"),
            ("tag.gpgsign", "false"),
        ):
            run("git", "config", key, value, cwd=self.repo)
        run("git", "remote", "add", "origin", str(self.remote), cwd=self.repo)
        self.shas = []
        for i in range(5):
            (self.repo / "f").write_text(str(i))
            run("git", "add", "f", cwd=self.repo)
            run("git", "commit", "-q", "-m", f"c{i}", cwd=self.repo)
            self.shas.append(run("git", "rev-parse", "HEAD", cwd=self.repo))
        day = rb.utc_day()
        for n, sha in enumerate(self.shas[:3], start=1):  # today's three ordinary slots are used
            run("git", "tag", "-a", f"release/{day}.{n}", sha, "-m", "x", cwd=self.repo)
        run("git", "push", "-q", "origin", "--tags", cwd=self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def incident(self, sha, reason="web sign-in down", dry_run=False):
        args = SimpleNamespace(
            repo=self.repo, remote="origin", sha=sha, reason=reason, dry_run=dry_run
        )
        out = StringIO()
        with redirect_stdout(out):
            code = rb.cmd_incident(args)
        return code, json.loads(out.getvalue().strip().splitlines()[-1])

    def test_takes_slot_four_past_the_cap_and_check_accepts_it(self):
        rb.send_notice = lambda *a, **k: (_ for _ in ()).throw(
            rb.Refused("no channel")
        )  # mail down: still ships
        code, result = self.incident(self.shas[3])
        self.assertEqual((code, result["claimed"], result["emailed"]), (0, True, False))
        self.assertTrue(result["tag"].endswith(".4"))
        remote_tags = run("git", "ls-remote", "--tags", "origin", cwd=self.repo)
        self.assertIn(result["tag"], remote_tags)
        rb.fetch_tags(self.repo, "origin")
        self.assertEqual(
            rb.validate(rb.read_entries(self.repo), self.shas[3])["tag"], result["tag"]
        )

    def test_the_same_commit_reuses_its_claim(self):
        rb.send_notice = lambda *a, **k: None
        first = self.incident(self.shas[4])[1]
        again = self.incident(self.shas[4])[1]
        self.assertEqual((again["tag"], again["reused"]), (first["tag"], True))

    def test_a_blank_reason_is_refused_and_dry_run_claims_nothing(self):
        with self.assertRaises(rb.Refused):
            self.incident(self.shas[3], reason="  ")
        _, result = self.incident(self.shas[3], dry_run=True)
        self.assertTrue(result["wouldClaim"])
        self.assertNotIn(".4", run("git", "ls-remote", "--tags", "origin", cwd=self.repo))


if __name__ == "__main__":
    unittest.main()
