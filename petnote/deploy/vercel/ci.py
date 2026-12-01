"""Read-only source and GitHub checks for an explicitly configured release job."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class GateError(RuntimeError):
    pass


def git(root, *arguments):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        result = subprocess.run(["git", "-C", str(root), *arguments], check=False, capture_output=True,
                                stdin=subprocess.DEVNULL, env=environment, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        raise GateError("Could not verify the release checkout.") from None
    if result.returncode:
        raise GateError("The release checkout could not be verified.")
    return result.stdout


def verify_checkout(root, expected, files=()):
    if not re.fullmatch(r"[0-9a-f]{40,64}", expected or ""):
        raise GateError("An exact lowercase commit SHA is required.")
    if git(root, "rev-parse", "HEAD").decode().strip() != expected:
        raise GateError("The checkout no longer matches the tested commit.")
    top = Path(git(root, "rev-parse", "--show-toplevel").decode().strip())
    if git(top, "status", "--porcelain=v1", "--untracked-files=all"):
        raise GateError("The release checkout must be clean.")
    flags = git(top, "ls-files", "-v", "-z").split(b"\0")
    if any(row and (row[:1].islower() or row[:1] == b"S") for row in flags):
        raise GateError("Hidden index changes are not allowed in a release checkout.")
    if git(root, "replace", "--list"):
        raise GateError("Replacement objects are not allowed in a release checkout.")
    tracked = {row.decode("utf-8") for row in git(root, "ls-files", "-z").split(b"\0") if row}
    if not set(files).issubset(tracked):
        raise GateError("Every packaged source must belong to the tested commit.")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubGate:
    """Only a current successful push/PR run can deploy its own tested SHA."""

    required_jobs = frozenset({"quality-and-browser", "compose-and-postgres"})

    def __init__(self, expected, target, project, production_project, environment=None):
        env = os.environ if environment is None else environment
        self.expected = expected
        self.target = target
        self.repository = env.get("GITHUB_REPOSITORY", "")
        self.run_id = env.get("GITHUB_RUN_ID", "")
        self.attempt = env.get("GITHUB_RUN_ATTEMPT", "")
        self.event_name = env.get("GITHUB_EVENT_NAME", "")
        self._github_token = env.get("GITHUB_TOKEN", "")
        self._vercel_token = env.get("VERCEL_TOKEN", "")
        if (env.get("GITHUB_ACTIONS") != "true"
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository)
                or not self.run_id.isdecimal() or not self.attempt.isdecimal()
                or not re.fullmatch(r"[0-9a-f]{40,64}", expected or "")):
            raise GateError("The deployment requires a verified GitHub Actions context.")
        if any(not value or any(c.isspace() for c in value)
               for value in (self._github_token, self._vercel_token)):
            raise GateError("Required deployment authentication is not configured.")
        if not re.fullmatch(r"prj_[A-Za-z0-9]+", production_project or ""):
            raise GateError("The production project identity is not configured.")
        if not re.fullmatch(r"prj_[A-Za-z0-9]+", project or ""):
            raise GateError("CI deployment requires an existing project ID.")
        try:
            event_path = Path(env["GITHUB_EVENT_PATH"])
            if event_path.stat().st_size > 1_048_576:
                raise ValueError
            self.event = json.loads(event_path.read_text(encoding="utf-8"))
            if not isinstance(self.event, dict):
                raise TypeError
        except (KeyError, OSError, ValueError, TypeError):
            raise GateError("Could not read the GitHub event context.") from None
        if self.event.get("repository", {}).get("full_name") != self.repository:
            raise GateError("The event does not belong to this repository.")
        if target == "production":
            if (self.event_name != "push" or env.get("GITHUB_REF") != "refs/heads/main"
                    or self.event.get("ref") != "refs/heads/main"
                    or self.event.get("after") != expected or project != production_project):
                raise GateError("Production deployment is restricted to the tested main push.")
        elif target == "preview":
            pr = self.event.get("pull_request", {})
            self.pr_number = self.event.get("number")
            if (self.event_name != "pull_request" or project == production_project
                    or env.get("PETNOTE_PREVIEW_DATABASE_ISOLATED") != "true"
                    or type(self.pr_number) is not int or self.pr_number < 1
                    or pr.get("head", {}).get("sha") != expected
                    or pr.get("head", {}).get("repo", {}).get("full_name") != self.repository
                    or pr.get("base", {}).get("repo", {}).get("full_name") != self.repository):
                raise GateError("Preview requires a trusted pull request and a separate configured project and database.")
        else:
            raise GateError("Unsupported release environment.")

    def request(self, path):
        request = Request("https://api.github.com/repos/" + self.repository + path, headers={
            "Authorization": "Bearer " + self._github_token,
            "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "PetNote-Release-Gate",
        })
        try:
            with build_opener(NoRedirects).open(request, timeout=20) as response:
                payload = response.read(2_097_153)
                if len(payload) > 2_097_152:
                    raise ValueError
                result = json.loads(payload)
                if not isinstance(result, dict):
                    raise TypeError
                return result
        except (HTTPError, URLError, OSError, ValueError, TypeError):
            raise GateError("GitHub could not verify the current release checks.") from None

    def verify(self):
        try:
            self._verify()
        except (AttributeError, TypeError):
            raise GateError("GitHub returned incomplete release metadata.") from None

    def _verify(self):
        run = self.request(f"/actions/runs/{self.run_id}")
        if (run.get("head_sha") != self.expected or run.get("event") != self.event_name
                or run.get("path") != ".github/workflows/petnote-ci.yml"
                or str(run.get("run_attempt")) != self.attempt
                or run.get("status") != "in_progress" or run.get("conclusion") is not None):
            raise GateError("The release workflow is stale, canceled or does not match the tested commit.")
        jobs = self.request(f"/actions/runs/{self.run_id}/attempts/{self.attempt}/jobs?per_page=100")
        matches = [job for job in jobs.get("jobs", []) if job.get("name") in self.required_jobs]
        if (len(matches) != len(self.required_jobs)
                or {job.get("name") for job in matches} != self.required_jobs
                or any(job.get("status") != "completed" or job.get("conclusion") != "success" for job in matches)):
            raise GateError("Both required CI jobs must succeed in this workflow attempt.")
        if self.target == "production":
            current = self.request("/git/ref/heads/main").get("object", {}).get("sha")
            if current != self.expected:
                raise GateError("A newer main commit exists; this release will not promote.")
        else:
            pr = self.request(f"/pulls/{self.pr_number}")
            if (pr.get("state") != "open" or pr.get("head", {}).get("sha") != self.expected
                    or pr.get("head", {}).get("repo", {}).get("full_name") != self.repository):
                raise GateError("The pull request is closed, changed or no longer trusted.")

    def cli_environment(self):
        # The deployment subprocess needs only its project-scoped Vercel credential.
        env = {key: value for key, value in os.environ.items()
               if key not in {"VERCEL_ORG_ID", "VERCEL_PROJECT_ID"}
               and not re.search(r"SECRET|PASSWORD|TOKEN|PRIVATE_KEY|API_KEY|DATABASE_URL", key)}
        env.update(VERCEL_TOKEN=self._vercel_token, VERCEL_TELEMETRY_DISABLED="1", NO_COLOR="1")
        return env
