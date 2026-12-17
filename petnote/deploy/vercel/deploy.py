"""Package, validate and stage PetNote; promote only with --promote.

Existing Vercel settings and secrets are never created, downloaded or changed.
Database migrations and reference-data writes are separate operator actions.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deploy.source_files import application_files, safe_source_file
from deploy.vercel.ci import GateError, GitHubGate, verify_checkout

CLI_VERSION = "67.0.0"
ROOT_FILES = (".python-version", "manage.py", "requirements.txt", "requirements.lock", "vercel.json")
BUILD_FILES = ("deploy/__init__.py", "deploy/vercel/__init__.py", "deploy/vercel/build.py")
LOCAL_ONLY_FILES = (
    "care/demo_fixtures.py",
    "care/management/commands/seed_demo.py",
    "care/management/commands/seed_references.py",
    "care/management/commands/tick_autorecords.py",
)
RELEASE_ASSETS = ("/static/care/statistics/overview-board.css", "/static/care/statistics/overview-a-source.js",
                   "/static/care/statistics/integrated.js", "/static/care/workspace/workspace.js", "/static/care/api-client.mjs")


class DeploymentError(RuntimeError):
    pass


def cli_command():
    command = shutil.which("vercel.cmd" if os.name == "nt" else "vercel")
    if command:
        return [command]
    command = shutil.which("npx.cmd" if os.name == "nt" else "npx")
    if not command:
        raise DeploymentError("Install Node.js or the Vercel CLI before deploying.")
    # Avoid Windows cmd AutoRun output when Node's installed npm entry is available.
    npm_entry = Path(command).parent / "node_modules/npm/bin/npx-cli.js"
    node = shutil.which("node")
    if node and npm_entry.is_file():
        return [node, str(npm_entry), "--yes", f"vercel@{CLI_VERSION}"]
    return [command, "--yes", f"vercel@{CLI_VERSION}"]


def redact_diagnostic(output, secrets=()):
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output or "")
    for value in secrets:
        if value:
            text = text.replace(value, "[redacted]")
    # Build tools occasionally echo connection strings, headers or environment values.
    text = re.sub(r"(?i)\b(?:postgres(?:ql)?|mysql|redis|amqps?)://[^\s\"'<>]+", "[redacted connection URL]", text)
    text = re.sub(r"(https?://)[^\s/@]+:[^\s/@]+@", r"\1[redacted]@", text)
    text = re.sub(
        r"(?im)(\b(?:[A-Z0-9_]*(?:SECRET|PASSWORD|TOKEN|PRIVATE_KEY|API_KEY|DATABASE_URL)[A-Z0-9_]*"
        r"|Authorization|Cookie|Set-Cookie|x-vercel-protection-bypass)\b[\"']?\s*[:=]\s*).*$",
        r"\1[redacted]", text,
    )
    text = re.sub(
        r"(?i)([?&](?:code|state|token|id_token|access_token|refresh_token|client_secret"
        r"|code_verifier|x-vercel-protection-bypass)=)[^&\s\"']+", r"\1[redacted]", text,
    )
    text = re.sub(r"\b(?:vcp_|gh[pousr]_)[A-Za-z0-9_]{16,}\b", "[redacted token]", text)
    text = re.sub(r"\b[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b", "[redacted token]", text)
    return text[-131072:]


def save_cli_diagnostic(directory, command, stdout, stderr, exit_status, secrets=()):
    # In particular, never persist API/environment responses or authenticated curl output.
    if directory is None or command not in {"deploy", "build"}:
        return None
    directory = Path(directory).resolve()
    if not directory.is_relative_to((ROOT / "tmp").resolve()):
        raise DeploymentError("Deployment diagnostics must stay inside the application's tmp directory.")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"{command}-{stamp}-{uuid4().hex[:8]}.log"
    content = (f"Vercel {command}; exit={exit_status}\n"
               f"STDOUT (redacted):\n{redact_diagnostic(stdout, secrets)}\n"
               f"STDERR (redacted):\n{redact_diagnostic(stderr, secrets)}\n")
    with path.open("x", encoding="utf-8") as log:
        log.write(content)
    path.chmod(0o600)
    return path


def run_cli(cli, arguments, *, cwd=ROOT, timeout=900, diagnostic_dir=None, environment=None):
    env = os.environ if environment is None else environment
    secrets = tuple(value for key, value in env.items()
                    if re.search(r"SECRET|PASSWORD|TOKEN|PRIVATE_KEY|API_KEY", key) and value)
    try:
        result = subprocess.run([*cli, *arguments], cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=timeout, env=environment)
    except subprocess.TimeoutExpired as error:
        log = save_cli_diagnostic(diagnostic_dir, arguments[0], error.stdout, error.stderr, "timeout", secrets)
        detail = f" Local diagnostic: {log}" if log else ""
        raise DeploymentError(f"Vercel {arguments[0]} timed out.{detail}") from None
    except OSError as error:
        raise DeploymentError(f"Vercel {arguments[0]} could not start ({type(error).__name__}).") from None
    if result.returncode:
        log = save_cli_diagnostic(diagnostic_dir, arguments[0], result.stdout, result.stderr, result.returncode, secrets)
        detail = f" Local diagnostic: {log}" if log else " Inspect its dashboard logs."
        raise DeploymentError(f"Vercel {arguments[0]} failed (exit {result.returncode}).{detail}")
    return result.stdout


def parse_json_output(output):
    text = output.decode("utf-8", errors="replace")
    # Some Windows cmd AutoRun configurations print an unrelated line before JSON.
    start = text.find("{")
    try:
        result, tail = json.JSONDecoder().raw_decode(text[start:]) if start >= 0 else (None, 0)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise DeploymentError("Vercel returned an unexpected JSON response.")
    return result


def deployment_url(value):
    value = str(value or "")
    if not value.startswith("https://"):
        value = "https://" + value
    parsed = urlsplit(value)
    if (not parsed.hostname or not parsed.hostname.endswith(".vercel.app")
            or parsed.username or parsed.password or parsed.port
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise DeploymentError("Vercel returned an unexpected deployment URL.")
    return value.rstrip("/")


def public_origin(value):
    parsed = urlsplit(value)
    if (any(character.isspace() for character in value)
            or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.port not in (None, 443) or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise DeploymentError("The public origin must be a single HTTPS origin.")
    return value.rstrip("/")


def package_sources(destination, *, root=None):
    root = ROOT if root is None else Path(root)
    wrapper = safe_source_file(root, "requirements.txt").read_text(encoding="utf-8")
    directives = [line.strip() for line in wrapper.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if directives != ["-r requirements.lock"]:
        raise DeploymentError("Vercel packaging requires requirements.txt to reference only requirements.lock.")
    requirements = safe_source_file(root, "requirements.lock").read_bytes()
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    runtime_files = set(application_files(root)) - {Path(name) for name in LOCAL_ONLY_FILES}
    paths = sorted(runtime_files | {Path(name) for name in (*ROOT_FILES, *BUILD_FILES)},
                   key=lambda path: path.as_posix())
    manifest = {}
    for relative in paths:
        source = safe_source_file(root, relative)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        # Vercel native discovery does not reliably resolve nested -r files.
        if relative == Path("requirements.txt"):
            target.write_bytes(requirements)
        else:
            shutil.copyfile(source, target)
        manifest[relative.as_posix()] = hashlib.sha256(target.read_bytes()).hexdigest()
    return manifest


def scope_arguments(scope):
    return ["--scope", scope] if scope else []


def api(cli, path, scope, environment=None):
    return parse_json_output(run_cli(cli, ["api", path, "--method", "GET", *scope_arguments(scope), "--raw"],
                                     environment=environment))


def project_state(cli, project, scope, origin, environment=None, *, expected_owner=None):
    info = api(cli, "/v9/projects/" + quote(project, safe=""), scope, environment)
    if info.get("paused"):
        raise DeploymentError("The existing project is paused; resolve the pause before deploying.")
    project_id = info.get("id", "")
    if not re.fullmatch(r"prj_[A-Za-z0-9]+", project_id):
        raise DeploymentError("Could not verify the existing project.")
    link = None
    if expected_owner is not None:
        if (info.get("accountId") != expected_owner
                or not re.fullmatch(r"[A-Za-z0-9_-]+", info.get("name", ""))):
            raise DeploymentError("Could not verify the configured project owner and name.")
        # The verified link avoids CLI account/team lookups denied to project tokens.
        link = {"projectId": project_id, "orgId": expected_owner, "projectName": info["name"]}
    if info.get("rootDirectory") not in (None, "", "."):
        raise DeploymentError("This source package requires an application-root project with no Root Directory override.")
    current = info.get("targets", {}).get("production", {})
    if not current.get("url"):
        raise DeploymentError("Bootstrap this project separately before staging; a preview project needs its own synthetic database and initial deployment.")
    previous = deployment_url(current.get("url"))
    domains = api(cli, f"/v9/projects/{project_id}/domains?limit=100", scope, environment)
    if urlsplit(origin).hostname not in {item.get("name") for item in domains.get("domains", [])}:
        raise DeploymentError("The requested public origin does not belong to this Vercel project.")
    return project_id, previous, link


def parse_http_output(output):
    match = re.search(rb"(?:^|\r?\n)(HTTP/\S+ [0-9]{3}[^\r\n]*)\r?\n", output)
    if not match:
        raise DeploymentError("The deployment probe returned no HTTP response.")
    output = output[match.start(1):]
    while True:
        separator = re.search(rb"\r?\n\r?\n", output)
        if not separator:
            raise DeploymentError("The deployment probe returned incomplete HTTP headers.")
        header, body = output[:separator.start()], output[separator.end():]
        lines = header.splitlines()
        status = int(lines[0].split()[1])
        headers = {key.lower(): value for key, value in BytesParser().parsebytes(b"\r\n".join(lines[1:])).items()}
        if body.startswith(b"HTTP/"):
            output = body
            continue
        return status, headers, body


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_public(origin, path):
    request = Request(origin + path, headers={"User-Agent": "PetNote-Deployment-Check/1.0", "Accept-Encoding": "identity"})
    try:
        with build_opener(NoRedirects).open(request, timeout=30) as response:
            body = response.read(2_097_153)
            if len(body) > 2_097_152:
                raise DeploymentError("A public response exceeded the smoke-test size limit.")
            return response.status, {key.lower(): value for key, value in response.headers.items()}, body
    except HTTPError as error:
        with error:
            body = error.read(2_097_153)
            if len(body) > 2_097_152:
                raise DeploymentError("A public response exceeded the smoke-test size limit.")
            return error.code, {key.lower(): value for key, value in error.headers.items()}, body
    except OSError:
        raise DeploymentError("Could not reach the public HTTPS origin.") from None


class HomepageAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []
        self.has_stylesheet = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        stylesheet = tag == "link" and "stylesheet" in (attrs.get("rel") or "").split()
        if not (stylesheet or tag in {"script", "use", "img"}):
            return
        url = attrs.get("src" if tag in {"img", "script"} else "href") or ""
        parsed = urlsplit(url)
        if parsed.netloc or parsed.scheme or not parsed.path.startswith("/static/"):
            return
        suffix = ".css" if stylesheet else ".js" if tag == "script" else ".svg"
        if not parsed.path.endswith(suffix):
            return
        self.has_stylesheet |= stylesheet
        self.paths.append(parsed._replace(fragment="").geturl())


def api_smoke(fetch):
    """Prove the release can serve the UI contract without using an account or a real room."""
    def read(path, status):
        actual, headers, body = fetch(path)
        if (actual != status or "application/json" not in headers.get("content-type", "")
                or "no-store" not in headers.get("cache-control", "")):
            raise DeploymentError(f"Data API check failed (HTTP {actual}).")
        try:
            value = json.loads(body)
        except (UnicodeError, ValueError):
            raise DeploymentError("Data API returned unreadable JSON.") from None
        if not isinstance(value, dict) or value.get("api_version") != 1:
            raise DeploymentError("Data API version is missing.")
        return value

    root, bootstrap = "/api/v1/", "/api/v1/session/"
    restricted = root + "rooms/00000000-0000-0000-0000-000000000000/state/"
    index = read(root, 200).get("data")
    if not isinstance(index, dict) or not isinstance(index.get("routes"), list):
        raise DeploymentError("Data API route discovery is incomplete.")
    if index.get("base") != root or index.get("session") != bootstrap:
        raise DeploymentError("Data API discovery does not identify the expected mount.")
    available = {r["name"]: r for r in index["routes"] if isinstance(r, dict) and isinstance(r.get("name"), str)}
    required = {"session", "today", "records", "routine-schedule", "stock", "statistics-module"}
    for name in required:
        route = available.get(name, {})
        if (not isinstance(route.get("template"), str) or not isinstance(route.get("parameters"), list)
                or not isinstance(route.get("methods"), list) or "GET" not in route["methods"]):
            raise DeploymentError("Data API routes are missing or incomplete.")
    records = available["records"]
    if ("POST" not in records["methods"] or "{room_id}" not in records["template"]
            or {"name": "room_id", "type": "uuid"} not in records["parameters"]):
        raise DeploymentError("Record route is incompatible with the browser client.")
    session = read(bootstrap, 200).get("data")
    if not isinstance(session, dict) or session.get("identity") != "anonymous" or not session.get("csrf_token"):
        raise DeploymentError("Anonymous API bootstrap failed.")
    login = session.get("login_form")
    if (not isinstance(login, dict) or login.get("method") != "POST" or login.get("action") != "/auth/google/start/"
            or login.get("csrf_field") != "csrfmiddlewaretoken" or not isinstance(login.get("available"), bool)):
        raise DeploymentError("The browser cannot build the login form from its session.")
    catalogue_path = root + "breeds/"
    catalogue = read(catalogue_path, 200).get("data")
    if not isinstance(catalogue, dict) or not isinstance(catalogue.get("breeds"), list):
        raise DeploymentError("The registration breed catalogue is unavailable.")
    breeds = {(row.get("species"), row.get("key")) for row in catalogue["breeds"] if isinstance(row, dict)}
    if not {("dog", "dog-korean-jindo-dog"), ("cat", "cat-korean-shorthair")} <= breeds:
        raise DeploymentError("The registration catalogue is missing supported Korean pets.")
    denied = read(restricted, 401).get("error")
    if not isinstance(denied, dict) or denied.get("code") != "authentication_required":
        raise DeploymentError("Private data API did not require a session.")
    return [{"path": root, "status": 200}, {"path": bootstrap, "status": 200},
            {"path": catalogue_path, "status": 200}, {"path": restricted, "status": 401}]


def smoke(fetch, source):
    checks = []
    health = fetch("/health/")
    if health[0] != 200:
        raise DeploymentError(f"Health check returned HTTP {health[0]}.")
    try:
        healthy = json.loads(health[2]).get("status") == "ok"
    except (ValueError, AttributeError):
        healthy = False
    if not healthy or "no-store" not in health[1].get("cache-control", ""):
        raise DeploymentError("Health check did not confirm database readiness and private caching.")
    checks.append({"path": "/health/", "status": 200})
    checks.extend(api_smoke(fetch))
    status, headers, body = fetch("/")
    if status != 200 or "text/html" not in headers.get("content-type", "") or "펫노트".encode() not in body:
        raise DeploymentError(f"Homepage validation failed (HTTP {status}).")
    required = {"x-content-type-options": "nosniff", "x-frame-options": "DENY"}
    if any(headers.get(key) != value for key, value in required.items()):
        raise DeploymentError("Homepage security headers are missing.")
    if ("no-store" not in headers.get("cache-control", "")
            or "private" not in headers.get("cache-control", "")
            or "max-age=" not in headers.get("strict-transport-security", "")
            or "frame-ancestors 'none'" not in headers.get("content-security-policy", "")):
        raise DeploymentError("Homepage caching, HTTPS or content-security policy is incomplete.")
    checks.append({"path": "/", "status": status, "security_headers": True})
    parser = HomepageAssets()
    parser.feed(body.decode("utf-8"))
    if not parser.has_stylesheet:
        raise DeploymentError("Homepage has no bundled stylesheet.")
    for path in dict.fromkeys((*parser.paths, *RELEASE_ASSETS)):
        relative = Path(urlsplit(path).path.lstrip("/"))
        local = safe_source_file(source, relative)
        status, headers, body = fetch(path)
        expected_types = {".css": ("text/css",), ".js": ("text/javascript", "application/javascript"),
                          ".mjs": ("text/javascript", "application/javascript"), ".svg": ("image/svg+xml",)}[relative.suffix]
        if status != 200 or not any(value in headers.get("content-type", "") for value in expected_types):
            raise DeploymentError(f"Static asset validation failed (HTTP {status}).")
        digest = hashlib.sha256(body).hexdigest()
        if digest != hashlib.sha256(local.read_bytes()).hexdigest():
            raise DeploymentError("The deployment is not serving a packaged static asset.")
        checks.append({"path": path, "status": status, "sha256": digest})
    # A read-only probe must never trigger the scheduled worker.
    worker = fetch("/internal/automatic-records/")
    if worker[0] != 405 or "POST" not in worker[1].get("allow", "").split(", "):
        raise DeploymentError("The automatic-record worker did not reject a read-only request.")
    checks.append({"path": "/internal/automatic-records/", "status": 405})
    return checks


def source_commit(root):
    try:
        result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.decode("ascii", errors="ignore").strip()
    return value if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", value) else None


def current_deployment(cli, project_id, scope, environment=None):
    active = api(cli, f"/v9/projects/{project_id}", scope, environment)
    return deployment_url(active.get("targets", {}).get("production", {}).get("url"))


def verify_sources(source, hashes):
    for relative, expected in hashes.items():
        packaged = safe_source_file(source, relative).read_bytes()
        original = safe_source_file(ROOT, "requirements.lock" if relative == "requirements.txt" else relative).read_bytes()
        if hashlib.sha256(packaged).hexdigest() != expected or hashlib.sha256(original).hexdigest() != expected:
            raise DeploymentError("Application sources changed after packaging.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="petnote")
    parser.add_argument("--scope", default="petnote")
    parser.add_argument("--origin", default="https://petnote.duckdns.org")
    parser.add_argument("--target", choices=("production", "preview"), default="production")
    parser.add_argument("--preview-region", help="Vercel execution region of the isolated preview database.")
    parser.add_argument("--production-project", help="Existing production project ID; required for preview and CI.")
    parser.add_argument("--expected-commit", help="Exact tested commit; requires a clean tracked checkout.")
    parser.add_argument("--ci", action="store_true", help="Require current successful GitHub checks before a release.")
    parser.add_argument("--promote", action="store_true", help="Promote the verified staged production deployment.")
    parser.add_argument("--package-only", action="store_true", help="Create the local source package without contacting Vercel.")
    parser.add_argument("--output", type=Path, help="New result directory below this application's tmp directory.")
    args = parser.parse_args(argv)
    if args.preview_region and (args.target != "preview" or not re.fullmatch(r"[a-z]{3}[0-9]", args.preview_region)):
        parser.error("--preview-region requires a preview target and a Vercel region code")
    if args.package_only and args.promote:
        parser.error("--package-only cannot be combined with --promote")
    if args.target == "preview" and args.promote:
        parser.error("preview deployments cannot be promoted by this command")
    if args.ci and (args.package_only or not args.expected_commit):
        parser.error("--ci requires --expected-commit and a real deployment target")
    if args.ci and not re.fullmatch(r"team_[A-Za-z0-9]+", args.scope):
        parser.error("--ci requires --scope with the existing Vercel team ID")
    if args.target == "preview" and not re.fullmatch(r"prj_[A-Za-z0-9]+", args.production_project or ""):
        parser.error("preview requires --production-project with the existing production project ID")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in (args.project, args.scope)):
        parser.error("project and scope must be project identifiers or names")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = (args.output or ROOT / "tmp/deploy/vercel" / f"{stamp}-{uuid4().hex[:8]}").resolve()
    if not output.is_relative_to((ROOT / "tmp").resolve()):
        parser.error("--output must stay inside the application's tmp directory")
    output.mkdir(parents=True, exist_ok=False)
    manifest_path = output / "release.json"
    manifest = {"created_utc": stamp, "project": args.project, "scope": args.scope, "target": args.target,
                "status": "preparing", "database_changes": False,
                "git_commit": args.expected_commit or source_commit(ROOT)}
    try:
        origin = public_origin(args.origin)
        gate = GitHubGate(args.expected_commit, args.target, args.project, args.production_project) if args.ci else None
        environment = gate.cli_environment() if gate else None
        # Project-scoped tokens infer API scope; --scope triggers user/team lookups.
        cli_scope = None if args.ci else args.scope
        scope_flags = scope_arguments(cli_scope)
        if args.expected_commit:
            verify_checkout(ROOT, args.expected_commit)
        source = output / "source"
        manifest["sources"] = package_sources(source)
        manifest["origin"] = origin
        manifest["status"] = "packaged"

        def verify_release():
            verify_sources(source, manifest["sources"])
            if args.expected_commit:
                verify_checkout(ROOT, args.expected_commit, manifest["sources"])
            elif source_commit(ROOT) != manifest["git_commit"]:
                raise DeploymentError("The checkout changed after packaging.")
            if gate:
                gate.verify()

        if not args.package_only:
            verify_release()
            cli = cli_command()
            project_id, previous, link = project_state(cli, args.project, cli_scope, origin, environment,
                                                       expected_owner=args.scope if args.ci else None)
            if args.target == "preview" and project_id == args.production_project:
                raise DeploymentError("Preview cannot use the production project.")
            if args.ci and project_id != args.project:
                raise DeploymentError("The configured project identity changed.")
            manifest.update(project_id=project_id, previous_deployment=previous)
            if args.target == "production":
                manifest.update(rollback_command=[*cli, "rollback", previous, *scope_flags, "--yes"],
                                rollback_cwd=str(source))
            manifest["status"] = "linking"
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            # curl resolves automatic deployment protection through this local project link.
            if args.ci:
                link_directory = source / ".vercel"
                link_directory.mkdir(mode=0o700)
                (link_directory / "project.json").write_text(json.dumps(link) + "\n", encoding="utf-8")
            else:
                run_cli(cli, ["link", "--project", args.project, *scope_flags, "--yes"],
                        cwd=source, timeout=60, environment=environment)
            verify_release()
            target = ["--prod", "--skip-domain"] if args.target == "production" else ["--environment=preview"]
            if args.preview_region:
                target += ["--regions", args.preview_region]
                manifest["preview_region"] = args.preview_region
            arguments = ["deploy", *target, "--yes", "--project", project_id, *scope_flags]
            if args.expected_commit:
                arguments += ["--meta", f"petnoteCommit={args.expected_commit}"]
            if args.ci:
                arguments += ["--env", f"APP_ORIGIN={origin}", "--build-env", f"APP_ORIGIN={origin}"]
            manifest["status"] = "deploying"
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            result = run_cli(cli, arguments, cwd=source, diagnostic_dir=output / "logs", environment=environment)
            urls = re.findall(rb"(?m)^https://[A-Za-z0-9.-]+\.vercel\.app/?\s*$", result)
            if len(urls) != 1:
                raise DeploymentError("Could not identify the new deployment URL.")
            staged = deployment_url(urls[0].decode().strip())
            manifest.update(staged_deployment=staged, status="staged")
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            info = api(cli, "/v13/deployments/" + quote(urlsplit(staged).hostname, safe=""), cli_scope, environment)
            if (info.get("projectId") != project_id or info.get("readyState") != "READY"
                    or (args.target == "preview" and info.get("target") not in (None, "preview"))
                    or (args.target == "production" and info.get("target") != "production")
                    or (args.expected_commit and info.get("meta", {}).get("petnoteCommit") != args.expected_commit)):
                raise DeploymentError("Vercel did not confirm the expected project, environment and source commit.")

            def fetch_staged(path):
                data = run_cli(cli, ["curl", path, "--deployment", staged,
                                    *scope_flags, "--", "--silent", "--show-error", "--compressed",
                                    "--max-time", "30", "--max-filesize", "2097152", "--include"],
                               cwd=source, timeout=60, environment=environment)
                return parse_http_output(data)

            manifest["staged_checks"] = smoke(fetch_staged, source)
            verify_release()
            manifest["status"] = "verified_preview" if args.target == "preview" else "verified_staged"
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            if args.promote:
                verify_release()
                # Do not replace a deployment another operator published while this build ran.
                if current_deployment(cli, project_id, cli_scope, environment) != previous:
                    raise DeploymentError("Production changed during this release; promotion was stopped.")
                manifest["status"] = "promoting"
                manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
                try:
                    run_cli(cli, ["promote", staged, *scope_flags, "--yes"],
                            cwd=source, timeout=240, environment=environment)
                    manifest["status"] = "promoted_pending_verification"
                    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
                    manifest["public_checks"] = smoke(lambda path: fetch_public(origin, path), source)
                    if current_deployment(cli, project_id, cli_scope, environment) != staged:
                        raise DeploymentError("The project has not confirmed the promoted deployment as current.")
                except (DeploymentError, OSError, ValueError):
                    # A failed health check must not leave our unhealthy version active, or
                    # roll back an unrelated concurrent deployment. Failure to verify is fatal.
                    manifest["rollback_status"] = "not_attempted"
                    active = current_deployment(cli, project_id, cli_scope, environment)
                    if active == staged:
                        run_cli(cli, ["rollback", previous, *scope_flags, "--yes"],
                                cwd=source, timeout=240, environment=environment)
                        manifest["rollback_status"] = ("restored_previous" if current_deployment(
                            cli, project_id, cli_scope, environment) == previous else "restoration_unconfirmed")
                    elif active != previous:
                        manifest["rollback_status"] = "skipped_concurrent_deployment"
                    else:
                        manifest["rollback_status"] = "previous_unchanged"
                    raise DeploymentError("Promotion or public verification failed; review the recorded rollback status.") from None
                manifest["status"] = "promoted"
            if args.ci:
                # Only validated public metadata is exported; manifests and CLI output stay local.
                github_output = os.environ.get("GITHUB_OUTPUT")
                if github_output:
                    with Path(github_output).open("a", encoding="utf-8") as stream:
                        stream.write(f"deployment_url={staged}\ncommit={args.expected_commit}\nstatus={manifest['status']}\n")
        print(f"Release state: {manifest['status']}")
        return 0
    except (DeploymentError, GateError, ValueError, OSError) as error:
        manifest["failed_at"] = manifest["status"]
        manifest["status"] = "failed"
        manifest["error"] = str(error) if isinstance(error, (DeploymentError, GateError)) else type(error).__name__
        print(f"Deployment stopped: {manifest['error']}", file=sys.stderr)
        return 1
    finally:
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Release manifest: {manifest_path}")


if __name__ == "__main__":
    raise SystemExit(main())
