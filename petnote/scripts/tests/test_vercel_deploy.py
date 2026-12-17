"""Regression checks for deployment packaging and the staged release boundary."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from deploy.source_files import application_files, safe_source_file
from deploy.vercel import build as vercel_build
from deploy.vercel import deploy as deploy_vercel

CSS = b"body { color: #111; background: #fff; }\n"
JS = b"/* synthetic overview asset */\n"
HOME = '<!doctype html><title>펫노트</title><link rel="stylesheet" href="/static/care/app.css">'.encode()
HEADERS = {
    "content-type": "text/html; charset=utf-8",
    "cache-control": "private, no-store",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "strict-transport-security": "max-age=31536000",
    "content-security-policy": "default-src 'self'; frame-ancestors 'none'",
}
PREVIOUS = "https://petnote-previous-petnote.vercel.app"
STAGED = "https://petnote-next-petnote.vercel.app"


def sources(root):
    entries = {
        ".python-version": b"3.13\n",
        "manage.py": b"# entry\n",
        "requirements.txt": b"-r requirements.lock\n",
        "requirements.lock": b"# fixture\n",
        "vercel.json": b'{"framework":"django"}',
        "deploy/__init__.py": b"",
        "deploy/vercel/__init__.py": b"",
        "deploy/vercel/build.py": b"# validation\n",
        "care/models.py": b"# model\n",
        "care/data/breeds.json": b"{}",
        "config/settings.py": b"# settings\n",
        "templates/care/public/cover.html": HOME,
        "static/care/app.css": CSS,
        "static/care/statistics/overview-board.css": CSS,
        "static/care/statistics/overview-a-source.js": JS,
        "static/care/statistics/integrated.js": JS,
        "static/care/workspace/workspace.js": JS,
        "static/care/api-client.mjs": JS,
        "static/care/fonts/Manrope-OFL.txt": b"license",
    }
    for name, content in entries.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return entries


def response(path):
    headers = {"content-type": "application/json", "cache-control": "no-store, private"}
    if path == "/api/v1/":
        names = ("session", "today", "records", "routine-schedule", "stock", "statistics-module")
        routes = [{"name": name, "methods": ["GET", "POST"], "parameters": [{"name": "room_id", "type": "uuid"}],
                   "template": "rooms/{room_id}/" + name + "/"} for name in names]
        return 200, headers, json.dumps({"api_version": 1, "data": {
            "routes": routes, "base": "/api/v1/", "session": "/api/v1/session/"}}).encode()
    if path == "/api/v1/session/":
        return 200, headers, json.dumps({"api_version": 1, "data": {
            "identity": "anonymous", "csrf_token": "synthetic",
            "login_form": {"action": "/auth/google/start/", "method": "POST", "csrf_field": "csrfmiddlewaretoken",
                           "available": True}}}).encode()
    if path == "/api/v1/breeds/":
        return 200, headers, json.dumps({"api_version": 1, "data": {
            "breeds": [{"key": "cat-korean-shorthair", "species": "cat"},
                       {"key": "dog-korean-jindo-dog", "species": "dog"}]}}).encode()
    if path == "/api/v1/rooms/00000000-0000-0000-0000-000000000000/state/":
        return 401, headers, b'{"api_version":1,"error":{"code":"authentication_required"}}'
    if path == "/health/":
        return 200, {"content-type": "application/json", "cache-control": "private, no-store"}, b'{"status":"ok"}'
    if path == "/":
        return 200, dict(HEADERS), HOME
    if path == "/internal/automatic-records/":
        return 405, {"allow": "POST"}, b""
    if path.endswith((".js", ".mjs")):
        return 200, {"content-type": "text/javascript"}, JS
    return 200, {"content-type": "text/css"}, CSS


def wire(result):
    status, headers, body = result
    head = "\r\n".join([f"HTTP/2 {status}", *[f"{key}: {value}" for key, value in headers.items()]])
    return head.encode() + b"\r\n\r\n" + body


class SourceTests(unittest.TestCase):
    def test_entrypoint_packages_from_another_directory_without_runtime_values(self):
        application = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "application"
            sources(root)
            for relative in ("deploy/vercel/deploy.py", "deploy/vercel/ci.py", "deploy/source_files.py"):
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((application / relative).read_bytes())
            (root / ".env").write_text("local fixture", encoding="utf-8")
            environment = os.environ.copy()
            environment.update({
                "PYTHONUTF8": "1", "DATABASE_URL": "synthetic-runtime-value",
                "GOOGLE_CLIENT_SECRET": "synthetic-runtime-value",
            })
            completed = subprocess.run(
                [sys.executable, str(root / "deploy/vercel/deploy.py"), "--package-only"],
                cwd=folder, env=environment, capture_output=True, text=True,
                encoding="utf-8", timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            manifest_path = next((root / "tmp/deploy/vercel").glob("*/release.json"))
            manifest_text = manifest_path.read_text(encoding="utf-8")
            manifest = json.loads(manifest_text)
            self.assertEqual(manifest["status"], "packaged")
            self.assertIn("deploy/vercel/build.py", manifest["sources"])
            self.assertNotIn("deploy/vercel/deploy.py", manifest["sources"])
            self.assertNotIn(".env", manifest["sources"])
            self.assertNotIn("synthetic-runtime-value", manifest_text)
            self.assertNotIn("synthetic-runtime-value", completed.stdout + completed.stderr)

    def test_package_contains_required_runtime_files_and_excludes_local_data_and_tests(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "application"
            expected = sources(root)
            for name in ("care/tests/test_private.py", "config/.env", "care/data/care.sqlite3",
                         "static/care/client_secret.json", "care/data/archive.dump", "config/private.key"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("local fixture", encoding="utf-8")
            package = Path(folder) / "package"
            hashes = deploy_vercel.package_sources(package, root=root)
            self.assertEqual(set(hashes), set(expected))
            self.assertEqual(list(hashes), sorted(hashes))
            self.assertEqual(hashes["static/care/app.css"], hashlib.sha256(CSS).hexdigest())
            self.assertEqual((package / "care/data/breeds.json").read_bytes(), b"{}")
            self.assertEqual((package / "requirements.txt").read_bytes(), expected["requirements.lock"])
            self.assertEqual(hashes["requirements.txt"], hashlib.sha256(expected["requirements.lock"]).hexdigest())
            self.assertEqual((root / "requirements.txt").read_bytes(), expected["requirements.txt"])

    def test_vercel_omits_local_commands_but_preserves_shared_application_sources(self):
        application = Path(__file__).resolve().parents[2]
        local_only = (
            "care/demo_fixtures.py",
            "care/management/commands/seed_demo.py",
            "care/management/commands/seed_references.py",
            "care/management/commands/tick_autorecords.py",
        )
        runtime = (
            "care/management/commands/check_runtime_database_role.py",
            "care/management/commands/check_data_api_protection.py",
            "care/services/automatic_worker.py",
            "care/views/scheduled.py",
            "care/migrations/0001_initial.py",
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "application"
            expected = sources(root)
            content = b"# isolated packaging fixture\n"
            for relative in (*local_only, *runtime):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            expected.update({relative: content for relative in runtime})
            shared = set(application_files(root))
            self.assertTrue({Path(relative) for relative in local_only}.issubset(shared))
            package = Path(folder) / "package"
            hashes = deploy_vercel.package_sources(package, root=root)
            self.assertEqual(set(hashes), set(expected))
            ignore_lines = (application / ".vercelignore").read_text(encoding="utf-8").splitlines()
            for relative in local_only:
                with self.subTest(relative=relative):
                    self.assertFalse((package / relative).exists())
                    self.assertEqual((root / relative).read_bytes(), content)
                    self.assertIn(relative, ignore_lines)
            self.assertEqual(set(application_files(root)), shared)
            for relative in runtime:
                with self.subTest(relative=relative):
                    self.assertEqual((package / relative).read_bytes(), content)

    def test_additional_requirement_directives_cannot_be_silently_dropped(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "application"
            sources(root)
            for number, wrapper in enumerate((
                b"-r requirements.lock\nextra-package==1.0\n",
                b"-r requirements.lock\n-r other-requirements.txt\n",
                b"Django==5.2.18\n",
            )):
                with self.subTest(wrapper=wrapper):
                    (root / "requirements.txt").write_bytes(wrapper)
                    package = Path(folder) / f"package-{number}"
                    with self.assertRaises(deploy_vercel.DeploymentError):
                        deploy_vercel.package_sources(package, root=root)
                    self.assertFalse(package.exists())

    def test_traversal_and_missing_required_file_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for relative in ("../outside.py", root / "absolute.py", "missing.py"):
                with self.subTest(relative=relative), self.assertRaises(ValueError):
                    safe_source_file(root, relative)

    def test_root_file_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "application"
            sources(root)
            external = Path(folder) / "external"
            external.write_bytes(b"private fixture")
            (root / "manage.py").unlink()
            try:
                (root / "manage.py").symlink_to(external)
            except OSError:
                self.skipTest("This Windows account cannot create symlinks.")
            with self.assertRaises(ValueError):
                deploy_vercel.package_sources(Path(folder) / "package", root=root)

    def test_application_directory_link_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "application"
            root.mkdir()
            external = Path(folder) / "external"
            external.mkdir()
            (external / "settings.py").write_bytes(b"private fixture")
            try:
                (root / "config").symlink_to(external, target_is_directory=True)
            except OSError:
                self.skipTest("This Windows account cannot create symlinks.")
            with self.assertRaises(ValueError):
                list(application_files(root))


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.pool = mock.Mock(spec=["close", "close_pool"])
        self.connections = mock.Mock()
        self.connections.all.return_value = [self.pool]
        for patcher in (
            mock.patch("django.setup"),
            mock.patch("django.db.connections", self.connections),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("django.core.management.call_command")
        self.command = patcher.start()
        self.addCleanup(patcher.stop)

    def assert_pool_stopped(self):
        self.connections.all.assert_called_once_with(initialized_only=True)
        self.pool.close.assert_called_once_with()
        self.pool.close_pool.assert_called_once_with()

    def test_build_only_validates_even_if_old_initialization_flag_is_set(self):
        with mock.patch.dict(os.environ, {"VERCEL": "1", "PETNOTE_INITIALIZE_DB": "1"}, clear=True):
            vercel_build.main()
        self.assertEqual([call.args for call in self.command.call_args_list], [
            ("check", "--deploy", "--fail-level", "ERROR"),
            ("check_runtime_database_role",),
            ("migrate", "--check", "--noinput"),
            ("check_data_api_protection",),
        ])
        self.assert_pool_stopped()

    def test_missing_schema_stops_the_build_and_pool(self):
        self.command.side_effect = [None, None, SystemExit(1)]
        with mock.patch.dict(os.environ, {"VERCEL": "1"}, clear=True):
            with self.assertRaises(SystemExit):
                vercel_build.main()
        self.assertEqual(self.command.call_count, 3)
        self.assert_pool_stopped()

    def test_accidental_local_execution_is_rejected(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit):
                vercel_build.main()
        self.command.assert_not_called()
        self.connections.all.assert_not_called()

    def test_data_api_exposure_stops_the_build_and_pool(self):
        from django.core.management.base import CommandError
        self.command.side_effect = [None, None, None, CommandError("Data API protection failed")]
        with mock.patch.dict(os.environ, {"VERCEL": "1"}, clear=True):
            with self.assertRaises(CommandError):
                vercel_build.main()
        self.assertEqual(self.command.call_count, 4)
        self.assertEqual(self.command.call_args.args, ("check_data_api_protection",))
        self.assert_pool_stopped()

    def test_privileged_runtime_role_stops_before_schema_and_pool_is_closed(self):
        from django.core.management.base import CommandError
        self.command.side_effect = [None, CommandError("Runtime database role is too privileged")]
        with mock.patch.dict(os.environ, {"VERCEL": "1"}, clear=True):
            with self.assertRaises(CommandError):
                vercel_build.main()
        self.assertEqual(self.command.call_count, 2)
        self.assertEqual(self.command.call_args.args, ("check_runtime_database_role",))
        self.assert_pool_stopped()

    def test_non_pooled_connection_cleanup_does_not_require_postgresql(self):
        connection = mock.Mock(spec=["close"])
        self.connections.all.return_value = [connection]
        with mock.patch.dict(os.environ, {"VERCEL": "1"}, clear=True):
            vercel_build.main()
        connection.close.assert_called_once_with()

    def test_pool_is_stopped_even_if_connection_close_fails(self):
        self.pool.close.side_effect = OSError("Connection already closed")
        with mock.patch.dict(os.environ, {"VERCEL": "1"}, clear=True):
            with self.assertRaises(OSError):
                vercel_build.main()
        self.assert_pool_stopped()


class ProbeTests(unittest.TestCase):
    def test_public_probe_preserves_http_error_status_and_headers_without_following_redirects(self):
        error = HTTPError("https://example.invalid/internal/automatic-records/", 405, "Method Not Allowed",
                          {"Allow": "POST"}, io.BytesIO(b""))
        opener = mock.Mock()
        opener.open.side_effect = error
        with mock.patch.object(deploy_vercel, "build_opener", return_value=opener) as factory:
            result = deploy_vercel.fetch_public("https://example.invalid", "/internal/automatic-records/")
        self.assertEqual(result, (405, {"allow": "POST"}, b""))
        factory.assert_called_once_with(deploy_vercel.NoRedirects)

    def test_cli_prefix_and_proxy_headers_are_parsed(self):
        payload = b"unrelated Windows output\n" + wire((200, {}, b"")) + wire(response("/health/"))
        status, headers, body = deploy_vercel.parse_http_output(payload)
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(json.loads(body), {"status": "ok"})
        self.assertEqual(deploy_vercel.parse_json_output(b"prefix\n{\"id\":\"prj_example\"}\n"), {"id": "prj_example"})

    def test_invalid_response_does_not_pass(self):
        with self.assertRaises(deploy_vercel.DeploymentError):
            deploy_vercel.parse_http_output(b"login screen")
        with self.assertRaises(deploy_vercel.DeploymentError):
            deploy_vercel.parse_json_output(b"not JSON")

    def test_only_plain_https_origins_and_vercel_deployment_urls_are_accepted(self):
        for value in ("http://example.com", "https://user:pass@example.com", "https://example.com/path", "https://example.com/?key=x"):
            with self.subTest(value=value), self.assertRaises(deploy_vercel.DeploymentError):
                deploy_vercel.public_origin(value)
        for value in ("evil.example", "https://petnote.vercel.app.evil.example", "https://user:pass@petnote.vercel.app",
                      "https://petnote.vercel.app/?key=x"):
            with self.subTest(value=value), self.assertRaises(deploy_vercel.DeploymentError):
                deploy_vercel.deployment_url(value)

    def test_homepage_secondary_assets_and_svg_fragments_are_verified(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sources(root)
            (root / "static/care/figure.svg").write_bytes(b"<svg/>")
            home = HOME + (b'<script src="/static/care/statistics/integrated.js"></script>'
                b'<svg><use href="/static/care/figure.svg?v=2#chart1"></use>'
                b'</svg><img src="/static/care/figure.svg?v=2#chart2">')

            def fetch(path):
                if path == "/":
                    return 200, HEADERS, home
                if path == "/static/care/figure.svg?v=2":
                    return 200, {"content-type": "image/svg+xml"}, b"<svg/>"
                return response(path)

            checked = [row["path"] for row in deploy_vercel.smoke(fetch, root)]
            self.assertEqual(checked.count("/static/care/figure.svg?v=2"), 1)
            self.assertEqual(checked.count("/static/care/statistics/integrated.js"), 1)
            (root / "static/care/figure.svg").write_bytes(b"stale")
            with self.assertRaises(deploy_vercel.DeploymentError):
                deploy_vercel.smoke(fetch, root)

    def test_health_security_and_packaged_css_are_required(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sources(root)
            self.assertEqual(len(deploy_vercel.smoke(response, root)), 13)
            for route, result in (
                ("/api/v1/", (200, {"content-type":"application/json", "cache-control":"no-store"}, b'{"api_version":1,"data":{}}')),
                ("/api/v1/session/", (200, {"content-type":"application/json", "cache-control":"no-store"}, b'{"api_version":1,"data":{"identity":"account"}}')),
                ("/api/v1/breeds/", (200, {"content-type":"application/json", "cache-control":"no-store"},
                                      b'{"api_version":1,"data":{"breeds":[]}}')),
                ("/api/v1/rooms/00000000-0000-0000-0000-000000000000/state/", (200, {}, b'')),
                ("/health/", (503, {}, b"")),
                ("/health/", (200, {"cache-control": "no-store"}, b'{"status":"error"}')),
                ("/", (200, {**HEADERS, "x-frame-options": "SAMEORIGIN"}, HOME)),
                ("/", (200, {**HEADERS, "cache-control": "public"}, HOME)),
                ("/static/care/app.css", (200, {"content-type": "text/css"}, b"stale CSS")),
                ("/static/care/statistics/overview-board.css", (404, {}, b"")),
                ("/static/care/statistics/overview-a-source.js", (200, {"content-type": "text/javascript"}, b"stale JS")),
                ("/static/care/statistics/integrated.js", (200, {"content-type": "text/html"}, JS)),
                ("/internal/automatic-records/", (200, {"allow": "POST"}, b"")),
                ("/internal/automatic-records/", (405, {}, b"")),
            ):
                with self.subTest(route=route, result=result):
                    fetch = lambda path: result if path == route else response(path)
                    with self.assertRaises(deploy_vercel.DeploymentError):
                        deploy_vercel.smoke(fetch, root)

    def test_cli_error_output_is_not_exposed(self):
        failure = subprocess.CompletedProcess(["vercel"], 1, b"", b"synthetic-confidential-value")
        with mock.patch.object(deploy_vercel.subprocess, "run", return_value=failure):
            with self.assertRaises(deploy_vercel.DeploymentError) as raised:
                deploy_vercel.run_cli(["vercel"], ["api", "/v9/projects/petnote"])
        self.assertNotIn("synthetic-confidential-value", str(raised.exception))


class DiagnosticTests(unittest.TestCase):
    def test_ci_token_is_only_in_subprocess_environment_and_never_in_diagnostics(self):
        token = "synthetic-deployment-credential"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            failure = subprocess.CompletedProcess(["vercel"], 1, token.encode(), token.encode())
            with mock.patch.object(deploy_vercel, "ROOT", root), mock.patch.object(
                    deploy_vercel.subprocess, "run", return_value=failure) as run:
                with self.assertRaises(deploy_vercel.DeploymentError) as raised:
                    deploy_vercel.run_cli(["vercel"], ["deploy"], diagnostic_dir=root / "tmp/logs",
                                          environment={"VERCEL_TOKEN": token})
            self.assertNotIn(token, repr(run.call_args.args))
            self.assertEqual(run.call_args.kwargs["env"]["VERCEL_TOKEN"], token)
            saved = next((root / "tmp/logs").glob("*.log")).read_text(encoding="utf-8")
            self.assertNotIn(token, saved + str(raised.exception))

    def test_failed_deploy_retains_cause_but_redacts_sensitive_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "application"
            logs = root / "tmp/release/logs"
            stdout = b"Preparing build\nDATABASE_URL=postgresql://demo:fixture-db@db.example.invalid/app\n"
            stderr = (b"Error: cannot resolve project settings\nGOOGLE_CLIENT_SECRET=fixture-client\n"
                      b"Authorization: Bearer fixture-auth\nSet-Cookie: session=fixture-cookie\n"
                      b"https://example.invalid/callback?code=fixture-code&state=fixture-state\n")
            failure = subprocess.CompletedProcess(["vercel"], 1, stdout, stderr)
            with mock.patch.object(deploy_vercel, "ROOT", root):
                with mock.patch.object(deploy_vercel.subprocess, "run", return_value=failure):
                    with self.assertRaises(deploy_vercel.DeploymentError) as raised:
                        deploy_vercel.run_cli(["vercel"], ["deploy"], diagnostic_dir=logs)
            entries = list(logs.glob("deploy-*.log"))
            self.assertEqual(len(entries), 1)
            saved = entries[0].read_text(encoding="utf-8")
            self.assertIn("Error: cannot resolve project settings", saved)
            self.assertEqual(Path(str(raised.exception).split("Local diagnostic: ", 1)[1]), entries[0])
            for value in ("fixture-db", "fixture-client", "fixture-auth", "fixture-cookie", "fixture-code", "fixture-state"):
                self.assertNotIn(value, saved)
                self.assertNotIn(value, str(raised.exception))

    def test_api_environment_and_authenticated_response_output_are_never_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "application"
            logs = root / "tmp/release/logs"
            failure = subprocess.CompletedProcess(["vercel"], 1, b'{"value":"confidential fixture"}', b"private detail")
            with mock.patch.object(deploy_vercel, "ROOT", root):
                with mock.patch.object(deploy_vercel.subprocess, "run", return_value=failure):
                    for command in ("api", "env", "curl", "link", "whoami"):
                        with self.subTest(command=command), self.assertRaises(deploy_vercel.DeploymentError):
                            deploy_vercel.run_cli(["vercel"], [command], diagnostic_dir=logs)
            self.assertFalse(logs.exists())

    def test_partial_build_output_is_preserved_on_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "application"
            logs = root / "tmp/release/logs"
            timeout = subprocess.TimeoutExpired(["vercel"], 1, output=b"Compiling application", stderr=b"Build timeout")
            with mock.patch.object(deploy_vercel, "ROOT", root):
                with mock.patch.object(deploy_vercel.subprocess, "run", side_effect=timeout):
                    with self.assertRaises(deploy_vercel.DeploymentError):
                        deploy_vercel.run_cli(["vercel"], ["build"], diagnostic_dir=logs)
            saved = next(logs.glob("build-*.log")).read_text(encoding="utf-8")
            self.assertIn("Compiling application", saved)
            self.assertIn("exit=timeout", saved)

    def test_diagnostics_cannot_be_written_outside_application_tmp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "application"
            outside = Path(directory) / "outside"
            with mock.patch.object(deploy_vercel, "ROOT", root), self.assertRaises(deploy_vercel.DeploymentError):
                deploy_vercel.save_cli_diagnostic(outside, "deploy", b"", b"", 1)
            self.assertFalse(outside.exists())


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "application"
        sources(self.root)
        self.calls = []
        self.promoted = False
        self.paused = False
        self.domain = "petnote.duckdns.org"
        self.bad_health = False
        self.target = "production"
        self.deployment_commit = None
        self.other_deployment = None
        self.rolled_back = False
        self.previous_url = PREVIOUS
        self.owner = "team_example"
        self.project_name = "petnote"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(deploy_vercel, "ROOT", self.root))
        self.stack.enter_context(mock.patch.object(deploy_vercel, "cli_command", return_value=["vercel"]))
        self.stack.enter_context(mock.patch.object(deploy_vercel, "run_cli", side_effect=self.cli))
        self.stack.enter_context(mock.patch.object(deploy_vercel, "fetch_public", side_effect=lambda origin, path: response(path)))

    def cli(self, cli, arguments, **kwargs):
        self.calls.append(arguments)
        if arguments[0] == "api":
            if "/domains?" in arguments[1]:
                return json.dumps({"domains": [{"name": self.domain}]}).encode()
            if "/v13/deployments/" in arguments[1]:
                return json.dumps({"projectId": "prj_example", "readyState": "READY", "target": self.target,
                                   "meta": {"petnoteCommit": self.deployment_commit or deploy_vercel.source_commit(self.root)}}).encode()
            return json.dumps({"id": "prj_example", "accountId": self.owner, "name": self.project_name,
                               "paused": self.paused, "rootDirectory": None,
                               "targets": {"production": {"url": self.other_deployment or (STAGED if self.promoted else self.previous_url)}},
                               "env": [{"value": "synthetic-confidential-value"}]}).encode()
        if arguments[0] == "link":
            link = Path(kwargs["cwd"]) / ".vercel"
            link.mkdir()
            (link / "project.json").write_text("{\"projectId\":\"prj_example\"}", encoding="utf-8")
            return b""
        if arguments[0] == "deploy":
            pending = json.loads((self.root / "tmp/release/release.json").read_text(encoding="utf-8"))
            self.assertEqual(pending["status"], "deploying")
            self.assertEqual(pending["previous_deployment"], PREVIOUS)
            return b"Windows startup message\n" + STAGED.encode() + b"\n"
        if arguments[0] == "curl":
            self.assertNotIn("--project", arguments)
            self.assertEqual(Path(kwargs["cwd"]), self.root / "tmp/release/source")
            self.assertTrue((Path(kwargs["cwd"]) / ".vercel/project.json").is_file())
            if self.bad_health and arguments[1] == "/health/":
                return wire((503, {}, b""))
            return wire(response(arguments[1]))
        if arguments[0] == "promote":
            flags = ["--scope", "petnote"] if "--scope" in arguments else []
            self.assertEqual(arguments, ["promote", STAGED, *flags, "--yes"])
            self.assertEqual(Path(kwargs["cwd"]), self.root / "tmp/release/source")
            self.assertTrue((Path(kwargs["cwd"]) / ".vercel/project.json").is_file())
            self.promoted = True
            return b""
        if arguments[0] == "rollback":
            flags = ["--scope", "petnote"] if "--scope" in arguments else []
            self.assertEqual(arguments, ["rollback", PREVIOUS, *flags, "--yes"])
            self.promoted = False
            self.rolled_back = True
            return b""
        self.fail("Unexpected command that could change project settings.")

    def release(self, *arguments):
        output = self.root / "tmp/release"
        result = deploy_vercel.main(["--output", str(output), *arguments])
        manifest_text = (output / "release.json").read_text(encoding="utf-8")
        self.assertNotIn("synthetic-confidential-value", manifest_text)
        return result, json.loads(manifest_text)

    def test_default_stages_and_verifies_without_promotion_or_environment_changes(self):
        result, manifest = self.release()
        self.assertEqual(result, 0)
        self.assertEqual(manifest["status"], "verified_staged")
        self.assertFalse(self.promoted)
        deploy = next(call for call in self.calls if call[0] == "deploy")
        self.assertIn("--prod", deploy)
        self.assertIn("--skip-domain", deploy)
        self.assertNotIn("--build-env", deploy)
        self.assertEqual(manifest["previous_deployment"], PREVIOUS)
        self.assertIn(PREVIOUS, manifest["rollback_command"])
        self.assertNotIn("--project", manifest["rollback_command"])
        self.assertEqual(manifest["rollback_command"][-1], "--yes")
        self.assertEqual(Path(manifest["rollback_cwd"]), self.root / "tmp/release/source")

    def test_promotion_requires_flag_and_verifies_current_production(self):
        result, manifest = self.release("--promote")
        self.assertEqual(result, 0)
        self.assertTrue(self.promoted)
        self.assertEqual(manifest["status"], "promoted")
        self.assertEqual(len(manifest["public_checks"]), 13)

    def test_manual_release_rejects_a_different_deployed_commit_before_promotion(self):
        sha = self.prepare_ci()
        self.deployment_commit = "0" * 40
        result, manifest = self.release("--promote", "--expected-commit", sha)
        self.assertEqual(result, 1)
        self.assertIn("source commit", manifest["error"])
        self.assertFalse(any(call[0] in {"curl", "promote", "rollback"} for call in self.calls))

    def test_preview_never_uses_production_target_or_promotion(self):
        self.target = None
        result, manifest = self.release("--target", "preview", "--preview-region", "icn1", "--production-project", "prj_production")
        self.assertEqual(result, 0)
        self.assertEqual(manifest["status"], "verified_preview")
        self.assertNotIn("rollback_command", manifest)
        command = next(call for call in self.calls if call[0] == "deploy")
        self.assertIn("--environment=preview", command)
        self.assertEqual(command[command.index("--regions") + 1], "icn1")
        self.assertEqual(manifest["preview_region"], "icn1")
        self.assertNotIn("--prod", command)
        self.assertFalse(any(call[0] in {"promote", "rollback"} for call in self.calls))

    def test_preview_cannot_use_actual_production_project(self):
        result, _ = self.release("--target", "preview", "--production-project", "prj_example")
        self.assertEqual(result, 1)
        self.assertFalse(any(call[0] in {"link", "deploy", "promote"} for call in self.calls))

    def test_preview_cannot_pass_production_environment_validation(self):
        result, _ = self.release("--target", "preview", "--production-project", "prj_production")
        self.assertEqual(result, 1)
        self.assertFalse(self.promoted)

    def test_new_preview_project_cannot_accidentally_create_its_first_production_deployment(self):
        self.previous_url = None
        result, manifest = self.release("--target", "preview", "--production-project", "prj_production")
        self.assertEqual(result, 1)
        self.assertIn("Bootstrap this project separately", manifest["error"])
        self.assertFalse(any(call[0] in {"link", "deploy", "promote"} for call in self.calls))

    def test_preview_promote_option_and_missing_ci_configuration_fail_before_cloud_calls(self):
        for arguments in (("--target", "preview", "--promote"), ("--preview-region", "icn1"), ("--ci",)):
            with self.subTest(arguments=arguments), mock.patch("sys.stderr", new=io.StringIO()):
                with self.assertRaises(SystemExit):
                    deploy_vercel.main(list(arguments))
        self.assertEqual(self.calls, [])

    def prepare_ci(self):
        if not shutil.which("git"):
            self.skipTest("Git is required for source provenance checks.")
        (self.root / ".gitignore").write_text("tmp/\n", encoding="utf-8")
        for arguments in (("init", "-q"), ("add", "."),
                          ("-c", "user.name=PetNote Test", "-c", "user.email=", "commit", "-qm", "Test fixture")):
            completed = subprocess.run(["git", "-C", str(self.root), *arguments], capture_output=True, timeout=20)
            self.assertEqual(completed.returncode, 0, "Fixture Git operation failed.")
        sha = deploy_vercel.source_commit(self.root)
        event = Path(self.temporary.name) / "event.json"
        event.write_text(json.dumps({"repository": {"full_name": "petnote-example/application"},
                                     "ref": "refs/heads/main", "after": sha}), encoding="utf-8")
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "petnote-example/application",
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_PATH": str(event),
            "GITHUB_TOKEN": "synthetic-github-credential", "VERCEL_TOKEN": "synthetic-deployment-credential",
        }))
        return sha

    def ci_metadata(self, sha):
        return {
            "/actions/runs/123": {"head_sha": sha, "event": "push", "path": ".github/workflows/petnote-ci.yml",
                                  "run_attempt": 1, "status": "in_progress", "conclusion": None},
            "/actions/runs/123/attempts/1/jobs?per_page=100": {"jobs": [
                {"name": name, "status": "completed", "conclusion": "success"}
                for name in ("quality-and-browser", "compose-and-postgres")]},
            "/git/ref/heads/main": {"object": {"sha": sha}},
        }

    def test_ci_release_packages_and_promotes_only_the_tested_clean_commit(self):
        sha = self.prepare_ci()
        metadata = self.ci_metadata(sha)
        with mock.patch.object(deploy_vercel.GitHubGate, "request", side_effect=lambda path: metadata[path]):
            result, manifest = self.release("--ci", "--expected-commit", sha, "--project", "prj_example",
                                            "--scope", "team_example", "--production-project", "prj_example", "--promote")
        self.assertEqual(result, 0)
        self.assertEqual(manifest["git_commit"], sha)
        command = next(call for call in self.calls if call[0] == "deploy")
        self.assertIn("petnoteCommit=" + sha, command)
        self.assertIn("APP_ORIGIN=https://petnote.duckdns.org", command)
        self.assertNotIn("synthetic-deployment-credential", repr(self.calls))
        self.assertFalse(any(call[0] == "link" or "--scope" in call for call in self.calls))
        link = json.loads((self.root / "tmp/release/source/.vercel/project.json").read_text(encoding="utf-8"))
        self.assertEqual(link, {"projectId": "prj_example", "orgId": "team_example", "projectName": "petnote"})
        self.assertTrue(self.promoted)

    def test_ci_rejects_scope_slugs_before_any_cloud_call(self):
        with mock.patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit):
            deploy_vercel.main(["--ci", "--expected-commit", "a" * 40, "--scope", "petnote"])
        self.assertEqual(self.calls, [])

    def test_ci_rejects_project_owner_mismatch_before_link_or_deployment(self):
        sha = self.prepare_ci()
        self.owner = "team_other"
        metadata = self.ci_metadata(sha)
        with mock.patch.object(deploy_vercel.GitHubGate, "request", side_effect=lambda path: metadata[path]):
            result, manifest = self.release("--ci", "--expected-commit", sha, "--project", "prj_example",
                                            "--scope", "team_example", "--production-project", "prj_example")
        self.assertEqual(result, 1)
        self.assertIn("project owner", manifest["error"])
        self.assertFalse(any(call[0] in {"link", "deploy", "promote"} for call in self.calls))
        self.assertFalse((self.root / "tmp/release/source/.vercel").exists())

    def test_ci_rejects_missing_project_name_before_creating_local_link(self):
        self.project_name = ""
        with self.assertRaisesRegex(deploy_vercel.DeploymentError, "project owner"):
            deploy_vercel.project_state(["vercel"], "prj_example", None, "https://petnote.duckdns.org",
                                         expected_owner="team_example")
        self.assertFalse(any(call[0] in {"link", "deploy", "promote"} for call in self.calls))

    def test_ci_commit_that_becomes_stale_during_build_never_promotes(self):
        sha = self.prepare_ci()
        metadata = self.ci_metadata(sha)
        checks = 0
        def request(path):
            nonlocal checks
            if path == "/git/ref/heads/main":
                checks += 1
                if checks >= 3:
                    return {"object": {"sha": "b" * 40}}
            return metadata[path]
        with mock.patch.object(deploy_vercel.GitHubGate, "request", side_effect=request):
            result, manifest = self.release("--ci", "--expected-commit", sha, "--project", "prj_example",
                                            "--scope", "team_example", "--production-project", "prj_example", "--promote")
        self.assertEqual(result, 1)
        self.assertEqual(manifest["failed_at"], "staged")
        self.assertFalse(self.promoted)

    def test_changed_production_is_preserved_before_promotion(self):
        original = deploy_vercel.smoke
        def changed(fetch, source):
            result = original(fetch, source)
            self.other_deployment = "https://petnote-concurrent.vercel.app"
            return result
        with mock.patch.object(deploy_vercel, "smoke", side_effect=changed):
            result, _ = self.release("--promote")
        self.assertEqual(result, 1)
        self.assertFalse(self.promoted)
        self.assertFalse(self.rolled_back)

    def test_failed_public_health_restores_only_our_promoted_deployment(self):
        with mock.patch.object(deploy_vercel, "fetch_public", return_value=(503, {}, b"")):
            result, manifest = self.release("--promote")
        self.assertEqual(result, 1)
        self.assertTrue(self.rolled_back)
        self.assertEqual(manifest["rollback_status"], "restored_previous")

    def test_lost_promotion_response_restores_only_the_confirmed_staged_version(self):
        original = self.cli
        def uncertain(cli, arguments, **kwargs):
            result = original(cli, arguments, **kwargs)
            if arguments[0] == "promote":
                raise deploy_vercel.DeploymentError("Vercel promote timed out.")
            return result
        with mock.patch.object(deploy_vercel, "run_cli", side_effect=uncertain):
            result, manifest = self.release("--promote")
        self.assertEqual(result, 1)
        self.assertTrue(self.rolled_back)
        self.assertEqual(manifest["failed_at"], "promoting")
        self.assertEqual(manifest["rollback_status"], "restored_previous")

    def test_failed_public_health_preserves_concurrent_deployment(self):
        def unavailable(origin, path):
            self.other_deployment = "https://petnote-concurrent.vercel.app"
            return 503, {}, b""
        with mock.patch.object(deploy_vercel, "fetch_public", side_effect=unavailable):
            result, manifest = self.release("--promote")
        self.assertEqual(result, 1)
        self.assertFalse(self.rolled_back)
        self.assertEqual(manifest["rollback_status"], "skipped_concurrent_deployment")

    def test_changed_source_during_build_stops_before_promotion(self):
        original = deploy_vercel.smoke
        def changed(fetch, source):
            result = original(fetch, source)
            (self.root / "care/models.py").write_text("# changed source\n", encoding="utf-8")
            return result
        with mock.patch.object(deploy_vercel, "smoke", side_effect=changed):
            result, _ = self.release("--promote")
        self.assertEqual(result, 1)
        self.assertFalse(self.promoted)

    def test_bad_stage_never_promotes(self):
        self.bad_health = True
        result, manifest = self.release("--promote")
        self.assertEqual(result, 1)
        self.assertEqual(manifest["failed_at"], "staged")
        self.assertFalse(self.promoted)

    def test_wrong_domain_never_uploads(self):
        self.domain = "different.example"
        result, manifest = self.release()
        self.assertEqual(result, 1)
        self.assertEqual(manifest["failed_at"], "packaged")
        self.assertFalse(any(call[0] == "deploy" for call in self.calls))

    def test_paused_project_never_uploads(self):
        self.paused = True
        result, _ = self.release()
        self.assertEqual(result, 1)
        self.assertFalse(any(call[0] == "deploy" for call in self.calls))

    def test_package_only_never_contacts_vercel(self):
        result, manifest = self.release("--package-only")
        self.assertEqual(result, 0)
        self.assertEqual(manifest["status"], "packaged")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
