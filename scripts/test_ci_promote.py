"""The cloud release path: scripts/ci-promote.sh and scripts/request_release.sh.

Run: python3 scripts/test_ci_promote.py (or pytest).
ci-promote.sh runs against a real throwaway origin (a bare repository) holding this checkout's own
promote.sh, release_budget.py and publish helper, so every push, tag and refusal is git's own
behaviour.
request_release.sh runs against a local fake of the CircleCI v2 API. The same file serves every
land-once repository that releases with scripts/promote.sh.
"""

import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CI_PROMOTE = HERE / "ci-promote.sh"
REQUEST = HERE / "request_release.sh"
ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_NOSYSTEM": "1",
    "NO_PROXY": "127.0.0.1,localhost",
    "no_proxy": "127.0.0.1,localhost",
}
for name in (
    "PROMOTE_UNCHECKED",
    "RELEASE_INCIDENT",
    "RELEASE_URGENT_APP",
    "PROMOTE_DEPLOY_KEY_B64",
    "CIRCLE_BRANCH",
    "RELEASE_FULL",
):
    ENV.pop(name, None)


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True, check=True
    ).stdout.strip()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ci-promote-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.origin = self.root / "origin.git"
        git(self.root, "init", "-q", "--bare", "-b", "develop", str(self.origin))
        self.work = self.root / "work"
        git(self.root, "clone", "-q", str(self.origin), str(self.work))
        (self.work / "scripts").mkdir()
        # This repository's own release scripts, whatever its ref-publishing helper is called.
        for path in [
            HERE / name
            for name in ("promote.sh", "release_budget.py", "ci-promote.sh", "request_release.sh")
        ] + sorted(HERE.glob("*publish*.py")):
            shutil.copy(path, self.work / "scripts" / path.name)
        (self.work / "scripts" / "release-checks.sh").write_text("#!/usr/bin/env bash\nexit 0\n")
        (self.work / "f.txt").write_text("one\n")
        git(self.work, "add", ".")
        git(self.work, "commit", "-q", "-m", "one")
        git(self.work, "push", "-q", "origin", "HEAD:refs/heads/develop", "HEAD:refs/heads/main")
        (self.work / "f.txt").write_text("two\n")
        git(self.work, "commit", "-qam", "two")
        git(self.work, "push", "-q", "origin", "HEAD:refs/heads/develop")
        self.sha = git(self.work, "rev-parse", "HEAD")
        self.main = git(self.work, "rev-parse", "HEAD~1")

    def env(self, **extra):
        return {
            **ENV,
            "HOME": str(self.home),
            "CIRCLE_BRANCH": "develop",
            "PROMOTE_SUMMARY_DIR": str(self.root / "summary"),
            **extra,
        }

    def ci(self, **extra):
        return subprocess.run(
            ["bash", "scripts/ci-promote.sh"],
            cwd=self.work,
            env=self.env(**extra),
            capture_output=True,
            text=True,
        )

    def key(self):
        if not shutil.which("ssh-keygen"):
            self.skipTest("ssh-keygen (openssh-client) is not installed")
        path = self.root / "k"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
        return base64.b64encode(path.read_bytes()).decode()

    def summary(self):
        return json.loads((self.root / "summary" / "summary.json").read_text())

    def remote(self, ref):
        return git(self.work, "ls-remote", "origin", ref).split("\t")[0]


class CiPromote(Fixture):
    def test_refuses_a_short_sha(self):
        r = self.ci(RELEASE_SHA=self.sha[:12], RELEASE_MODE="daily")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("40-character", r.stderr)

    def test_refuses_an_unknown_mode(self):
        r = self.ci(RELEASE_SHA=self.sha, RELEASE_MODE="force")
        self.assertEqual(r.returncode, 2)
        self.assertIn("release_mode", r.stderr)

    def test_incident_and_owner_approved_need_a_reason(self):
        for mode in ("incident", "owner-approved", "urgent"):
            r = self.ci(RELEASE_SHA=self.sha, RELEASE_MODE=mode, RELEASE_REASON="  ")
            self.assertEqual(r.returncode, 2, mode)
            self.assertIn("needs release_reason", r.stderr)

    def test_urgent_needs_amal_or_thurayya(self):
        r = self.ci(
            RELEASE_SHA=self.sha,
            RELEASE_MODE="urgent",
            RELEASE_REASON="crash",
            RELEASE_URGENT_APP="other",
        )
        self.assertEqual(r.returncode, 2)
        self.assertIn("amal or thurayya", r.stderr)

    def test_runs_only_on_a_develop_pipeline(self):
        r = self.ci(RELEASE_SHA=self.sha, RELEASE_MODE="dry-run", CIRCLE_BRANCH="feature")
        self.assertEqual(r.returncode, 2)
        self.assertIn("only on a develop pipeline", r.stderr)

    def test_apply_without_the_deploy_key_refuses_and_moves_nothing(self):
        r = self.ci(RELEASE_SHA=self.sha, RELEASE_MODE="daily")
        self.assertEqual(r.returncode, 2)
        self.assertIn("PROMOTE_DEPLOY_KEY_B64 is not set", r.stderr)
        self.assertEqual(self.remote("refs/heads/main"), self.main)

    def test_dry_run_needs_no_key_and_moves_nothing(self):
        r = self.ci(RELEASE_SHA=self.sha, RELEASE_MODE="dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dry run", r.stdout)
        self.assertEqual(self.remote("refs/heads/main"), self.main)
        self.assertFalse(self.summary()["promoted"])

    def test_an_injected_unchecked_escape_is_ignored(self):
        # No receipt and no checks may run: release-checks.sh fails; PROMOTE_UNCHECKED is dropped.
        (self.work / "scripts" / "release-checks.sh").write_text("#!/usr/bin/env bash\nexit 1\n")
        git(self.work, "commit", "-qam", "red checks")
        git(self.work, "push", "-q", "origin", "HEAD:refs/heads/develop")
        sha = git(self.work, "rev-parse", "HEAD")
        r = self.ci(
            RELEASE_SHA=sha,
            RELEASE_MODE="daily",
            PROMOTE_DEPLOY_KEY_B64=self.key(),
            PROMOTE_UNCHECKED="sneak",
        )
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.remote("refs/heads/main"), self.main)

    def test_daily_runs_the_checks_claims_the_slot_and_fast_forwards_main(self):
        r = self.ci(RELEASE_SHA=self.sha, RELEASE_MODE="daily", PROMOTE_DEPLOY_KEY_B64=self.key())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.remote("refs/heads/main"), self.sha)
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        self.assertTrue(self.remote(f"refs/tags/release/{day}.1"))
        self.assertTrue(self.summary()["promoted"])
        self.assertEqual(self.summary()["release_tags_today"], [f"release/{day}.1"])
        self.assertFalse((self.home / ".ssh" / "land_once_promote").exists(), "key removed on exit")

    def test_a_commit_not_on_develop_is_refused_by_promote(self):
        git(self.work, "checkout", "-q", "-b", "side")
        (self.work / "f.txt").write_text("side\n")
        git(self.work, "commit", "-qam", "side")
        sha = git(self.work, "rev-parse", "HEAD")
        git(self.work, "push", "-q", "origin", "HEAD:refs/heads/side")
        git(self.work, "checkout", "-q", "develop")
        r = self.ci(RELEASE_SHA=sha, RELEASE_MODE="daily", PROMOTE_DEPLOY_KEY_B64=self.key())
        self.assertEqual(r.returncode, 2)
        self.assertIn("not on develop", r.stderr)
        self.assertEqual(self.remote("refs/heads/main"), self.main)


class FakeCircleCI(BaseHTTPRequestHandler):
    workflow_status = "success"
    triggered: list = []
    # A project can also hold one-off GitHub App pipelines; only the OAuth one is the repository's own.
    OWN = {"id": "def-own", "config_source": {"provider": "github_oauth"}}
    ONE_OFF = {"id": "def-one-off", "config_source": {"provider": "github_app"}}
    definitions: list = [ONE_OFF, OWN]
    early_404s = 0  # CircleCI answers 404 for a pipeline's workflows just after the trigger

    def log_message(self, *args):
        pass

    def reply(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        FakeCircleCI.triggered.append((self.path, json.loads(self.rfile.read(length))))
        self.reply({"id": "p-1", "number": 7, "state": "created"}, 201)

    def do_GET(self):
        if self.path == "/pipeline/p-1/workflow" and FakeCircleCI.early_404s > 0:
            FakeCircleCI.early_404s -= 1
            self.reply({"message": "Not found"}, 404)
        elif self.path == "/project/gh/o/r":
            self.reply({"id": "proj-1"})
        elif self.path == "/projects/proj-1/pipeline-definitions":
            self.reply({"items": FakeCircleCI.definitions})
        elif self.path == "/pipeline/p-1":
            self.reply({"id": "p-1", "number": 7, "state": "created", "errors": []})
        elif self.path == "/pipeline/p-1/workflow":
            self.reply({"items": [{"id": "w-1", "name": "promote"}]})
        elif self.path == "/workflow/w-1":
            self.reply({"id": "w-1", "status": FakeCircleCI.workflow_status})
        else:
            self.reply({"message": "not found"}, 404)


class RequestRelease(Fixture):
    def setUp(self):
        super().setUp()
        FakeCircleCI.triggered = []
        FakeCircleCI.workflow_status = "success"
        FakeCircleCI.early_404s = 0
        FakeCircleCI.definitions = [FakeCircleCI.ONE_OFF, FakeCircleCI.OWN]
        self.server = HTTPServer(("127.0.0.1", 0), FakeCircleCI)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, *args):
        env = self.env(
            CIRCLECI_API=f"http://127.0.0.1:{self.server.server_port}",
            CIRCLECI_TOKEN="t",
            REQUEST_RELEASE_SLUG="gh/o/r",
            REQUEST_RELEASE_POLL="0",
        )
        return subprocess.run(
            ["bash", "scripts/request_release.sh", *args],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_triggers_develop_with_the_parameters_and_follows_to_success(self):
        r = self.request(self.sha[:10], "incident", "sign-in broken")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        path, body = FakeCircleCI.triggered[0]
        self.assertEqual(path, "/project/gh/o/r/pipeline/run")
        self.assertEqual(
            body,
            {
                "definition_id": "def-own",
                "config": {"branch": "develop"},
                "checkout": {"branch": "develop"},
                "parameters": {
                    "release_sha": self.sha,
                    "release_mode": "incident",
                    "release_reason": "sign-in broken",
                    "release_urgent_app": "",
                },
            },
        )
        self.assertIn("https://app.circleci.com/pipelines/gh/o/r/7/workflows/w-1", r.stdout)
        self.assertIn("final: success", r.stdout)

    def test_refuses_without_triggering_when_the_pipeline_is_not_clear(self):
        for definitions in ([FakeCircleCI.ONE_OFF], [FakeCircleCI.OWN, FakeCircleCI.OWN]):
            FakeCircleCI.definitions = definitions
            r = self.request(self.sha)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("did not name one pipeline", r.stderr)
        self.assertEqual(FakeCircleCI.triggered, [])

    def test_waits_through_the_early_404_for_a_new_pipeline(self):
        FakeCircleCI.early_404s = 2
        r = self.request(self.sha)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("final: success", r.stdout)

    def test_a_not_run_workflow_ends_the_wait(self):
        FakeCircleCI.workflow_status = "not_run"
        r = self.request(self.sha)
        self.assertEqual(r.returncode, 1)
        self.assertIn("final: not_run", r.stdout)

    def test_a_failed_workflow_exits_1(self):
        FakeCircleCI.workflow_status = "failed"
        r = self.request(self.sha)
        self.assertEqual(r.returncode, 1)
        self.assertIn("final: failed", r.stdout)

    def test_refuses_a_commit_not_on_develop_without_triggering(self):
        git(self.work, "checkout", "-q", "-b", "side")
        (self.work / "f.txt").write_text("side\n")
        git(self.work, "commit", "-qam", "side")
        r = self.request(git(self.work, "rev-parse", "HEAD"))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(FakeCircleCI.triggered, [])

    def test_mode_rules(self):
        self.assertEqual(self.request(self.sha, "incident").returncode, 2)
        self.assertEqual(self.request(self.sha, "urgent", "x", "other").returncode, 2)
        self.assertEqual(self.request(self.sha, "force").returncode, 2)
        self.assertEqual(FakeCircleCI.triggered, [])


if __name__ == "__main__":
    unittest.main()
