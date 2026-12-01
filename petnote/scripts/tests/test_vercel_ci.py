"""CI release gates use tested Git objects and live workflow/branch metadata."""
import copy
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy.vercel import ci

SHA = "a" * 40
NEW_SHA = "b" * 40
REPOSITORY = "petnote-example/application"


class GitHubGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "event.json"
        self.env = {
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_PATH": str(self.path),
            "GITHUB_TOKEN": "synthetic-github-credential", "VERCEL_TOKEN": "synthetic-deployment-credential",
        }
        self.event = {"repository": {"full_name": REPOSITORY}, "ref": "refs/heads/main", "after": SHA}
        self.responses = {
            "/actions/runs/123": {
                "head_sha": SHA, "event": "push", "path": ".github/workflows/petnote-ci.yml",
                "run_attempt": 2, "status": "in_progress", "conclusion": None,
            },
            "/actions/runs/123/attempts/2/jobs?per_page=100": {"jobs": [
                {"name": name, "status": "completed", "conclusion": "success"}
                for name in ("quality-and-browser", "compose-and-postgres")
            ]},
            "/git/ref/heads/main": {"object": {"sha": SHA}},
        }

    def gate(self, target="production", project="prj_production"):
        self.path.write_text(json.dumps(self.event), encoding="utf-8")
        return ci.GitHubGate(SHA, target, project, "prj_production", self.env)

    def preview(self):
        self.env.update(GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/7/merge",
                        PETNOTE_PREVIEW_DATABASE_ISOLATED="true")
        self.event = {"repository": {"full_name": REPOSITORY}, "number": 7, "pull_request": {
            "head": {"sha": SHA, "repo": {"full_name": REPOSITORY}},
            "base": {"repo": {"full_name": REPOSITORY}},
        }}
        self.responses["/actions/runs/123"]["event"] = "pull_request"
        self.responses["/pulls/7"] = {"state": "open", "head": self.event["pull_request"]["head"]}
        return self.gate("preview", "prj_preview")

    def verify(self, gate):
        with mock.patch.object(gate, "request", side_effect=lambda path: copy.deepcopy(self.responses[path])):
            gate.verify()

    def test_current_main_push_requires_both_successful_jobs_from_same_attempt(self):
        gate = self.gate()
        self.verify(gate)
        jobs = self.responses["/actions/runs/123/attempts/2/jobs?per_page=100"]["jobs"]
        for result in ("failure", "cancelled", "skipped", "timed_out", None):
            with self.subTest(result=result):
                jobs[1]["conclusion"] = result
                with self.assertRaises(ci.GateError):
                    self.verify(gate)
        jobs.pop()
        with self.assertRaises(ci.GateError):
            self.verify(gate)

    def test_old_commit_canceled_run_wrong_attempt_or_workflow_cannot_release(self):
        gate = self.gate()
        run = self.responses["/actions/runs/123"]
        for key, value in (("head_sha", NEW_SHA), ("run_attempt", 1), ("status", "completed"),
                           ("conclusion", "cancelled"), ("path", ".github/workflows/other.yml")):
            with self.subTest(key=key):
                saved = run[key]
                run[key] = value
                with self.assertRaises(ci.GateError):
                    self.verify(gate)
                run[key] = saved
        self.responses["/git/ref/heads/main"]["object"]["sha"] = NEW_SHA
        with self.assertRaises(ci.GateError):
            self.verify(gate)

    def test_missing_authentication_or_non_main_push_is_rejected_without_request(self):
        for key in ("VERCEL_TOKEN", "GITHUB_TOKEN", "GITHUB_RUN_ID"):
            with self.subTest(key=key):
                value = self.env.pop(key)
                with self.assertRaises(ci.GateError):
                    self.gate()
                self.env[key] = value
        self.event["ref"] = "refs/heads/feature"
        with self.assertRaises(ci.GateError):
            self.gate()

    def test_preview_requires_same_repository_separate_project_and_confirmed_database(self):
        gate = self.preview()
        self.verify(gate)
        with self.assertRaises(ci.GateError):
            self.gate("preview", "prj_production")
        self.env.pop("PETNOTE_PREVIEW_DATABASE_ISOLATED")
        with self.assertRaises(ci.GateError):
            self.gate("preview", "prj_preview")
        self.env["PETNOTE_PREVIEW_DATABASE_ISOLATED"] = "true"
        self.event["pull_request"]["head"]["repo"]["full_name"] = "untrusted/application"
        with self.assertRaises(ci.GateError):
            self.gate("preview", "prj_preview")

    def test_closed_or_updated_pull_request_cannot_finish_release(self):
        gate = self.preview()
        self.responses["/pulls/7"]["state"] = "closed"
        with self.assertRaises(ci.GateError):
            self.verify(gate)
        self.responses["/pulls/7"]["state"] = "open"
        self.responses["/pulls/7"]["head"]["sha"] = NEW_SHA
        with self.assertRaises(ci.GateError):
            self.verify(gate)

    def test_cli_receives_no_github_or_other_service_credentials(self):
        gate = self.gate()
        with mock.patch.dict(os.environ, {
            **self.env, "DATABASE_URL": "synthetic-database-credential",
            "GOOGLE_CLIENT_SECRET": "synthetic-other-credential", "PATH": "test-path",
            "VERCEL_PROJECT_ID": "prj_wrong", "VERCEL_ORG_ID": "team_wrong",
        }, clear=True):
            environment = gate.cli_environment()
        self.assertEqual(environment["VERCEL_TOKEN"], self.env["VERCEL_TOKEN"])
        self.assertEqual(environment["PATH"], "test-path")
        for key in ("GITHUB_TOKEN", "DATABASE_URL", "GOOGLE_CLIENT_SECRET", "VERCEL_PROJECT_ID", "VERCEL_ORG_ID"):
            self.assertNotIn(key, environment)

    def test_api_failure_or_invalid_payload_is_not_exposed(self):
        gate = self.gate()
        opener = mock.Mock()
        opener.open.side_effect = OSError("synthetic-private-response")
        with mock.patch.object(ci, "build_opener", return_value=opener), self.assertRaises(ci.GateError) as raised:
            gate.request("/actions/runs/123")
        self.assertNotIn("synthetic-private-response", str(raised.exception))
        self.assertIsNone(ci.NoRedirects().redirect_request(None, None, 302, None, None, "https://other.invalid"))
        self.responses["/actions/runs/123/attempts/2/jobs?per_page=100"] = {"jobs": None}
        with self.assertRaises(ci.GateError):
            self.verify(gate)


@unittest.skipUnless(shutil.which("git"), "Git is required for source provenance checks.")
class CheckoutTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.file = self.root / "source.py"
        self.file.write_text("# original\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=PetNote Test", "-c", "user.email=", "commit", "-qm", "Test fixture")
        self.sha = self.git("rev-parse", "HEAD").strip()

    def git(self, *arguments):
        result = subprocess.run(["git", "-C", str(self.root), *arguments],
                                check=False, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, "Fixture Git operation failed.")
        return result.stdout

    def test_clean_exact_tracked_source_passes_and_wrong_commit_fails(self):
        ci.verify_checkout(self.root, self.sha, ["source.py"])
        with self.assertRaises(ci.GateError):
            ci.verify_checkout(self.root, NEW_SHA, ["source.py"])

    def test_dirty_untracked_and_ignored_untracked_source_cannot_be_packaged(self):
        self.file.write_text("# changed\n", encoding="utf-8")
        with self.assertRaises(ci.GateError):
            ci.verify_checkout(self.root, self.sha, ["source.py"])
        self.file.write_text("# original\n", encoding="utf-8")
        unknown = self.root / "new.py"
        unknown.write_text("# untracked\n", encoding="utf-8")
        with self.assertRaises(ci.GateError):
            ci.verify_checkout(self.root, self.sha, ["source.py"])
        unknown.unlink()
        (self.root / "ignored.py").write_text("# ignored\n", encoding="utf-8")
        with self.assertRaises(ci.GateError):
            ci.verify_checkout(self.root, self.sha, ["source.py", "ignored.py"])

    def test_assume_unchanged_and_skip_worktree_cannot_hide_modified_files(self):
        for flag, undo in (("--assume-unchanged", "--no-assume-unchanged"), ("--skip-worktree", "--no-skip-worktree")):
            with self.subTest(flag=flag):
                self.git("update-index", flag, "source.py")
                with self.assertRaises(ci.GateError):
                    ci.verify_checkout(self.root, self.sha, ["source.py"])
                self.git("update-index", undo, "source.py")


if __name__ == "__main__":
    unittest.main()
