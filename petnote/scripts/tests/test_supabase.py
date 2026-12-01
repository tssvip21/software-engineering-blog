"""Safety contracts for hosted PostgreSQL maintenance."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("supabase_maintenance",
    Path(__file__).resolve().parents[2] / "deploy" / "supabase.py")
maintenance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(maintenance)


class MaintenanceSafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {}, clear=True).start()
        self.parameters = {"host": "127.0.0.1", "port": "5432", "dbname": "application",
                           "user": "operator", "password": "synthetic-only", "sslmode": "disable",
                           "connect_timeout": "10"}

    def parse_parameters(self, value):
        os.environ[maintenance.MAINTENANCE_ENV] = value
        return maintenance.connection_parameters(maintenance.MAINTENANCE_ENV)

    def backup(self, **override):
        path = self.root / "snapshot.dump"
        path.write_bytes(b"synthetic backup")
        metadata = {"format": 1, "scope": "public", "sha256": maintenance.digest(path),
                    "source_identity": maintenance.identity(self.parameters),
                    "signature": {"tables": 1, "rows": 2, "sha256": "synthetic"},
                    "server_major": 17, "applied_migrations": [],
                    "created_utc": "2000-01-01T00:00:00+00:00", **override}
        maintenance.metadata_path(path).write_text(json.dumps(metadata), encoding="utf8")
        return path, metadata

    def test_session_connections_require_tls_outside_loopback(self):
        for value in ("postgresql://operator:synthetic-only@db.example.invalid/app?sslmode=disable",
                      "postgresql://operator:synthetic-only@db.example.invalid:6543/app?sslmode=require",
                      "postgresql://operator:synthetic-only@db.example.invalid/app?options=-csearch_path=private"):
            with self.subTest(value=value), self.assertRaises(maintenance.MaintenanceError):
                self.parse_parameters(value)
        result = self.parse_parameters("postgresql://operator:synthetic-only@db.example.invalid:5432/app?sslmode=require")
        self.assertEqual(result["sslmode"], "require")

    def test_connection_must_be_a_named_environment_variable(self):
        for variable in ("postgresql://operator:synthetic-only@localhost/app", "bad-name", ""):
            with self.subTest(variable=variable), self.assertRaises(maintenance.MaintenanceError):
                maintenance.connection_parameters(variable)

    def test_loopback_is_exact_not_hostname_substring(self):
        for host in ("localhost", "127.0.0.1", "::1"):
            self.assertTrue(maintenance.is_loopback(host))
        for host in ("localhost.example.invalid", "127.0.0.1.example.invalid", "192.0.2.1"):
            self.assertFalse(maintenance.is_loopback(host))

    def test_identity_ignores_password_but_binds_database(self):
        self.assertEqual(maintenance.identity(self.parameters),
                         maintenance.identity({**self.parameters, "password": "rotated-synthetic"}))
        self.assertNotEqual(maintenance.identity(self.parameters),
                            maintenance.identity({**self.parameters, "dbname": "other"}))

    def test_shared_pooler_different_tenants_have_different_identity(self):
        first = {**self.parameters, "host": "aws-0-region.pooler.supabase.com", "dbname": "postgres",
                 "user": "operator.project_one"}
        second = {**first, "user": "operator.project_two"}
        self.assertNotEqual(maintenance.identity(first), maintenance.identity(second))

    def test_publication_never_overwrites_existing_file(self):
        source = self.root / "temporary"
        target = self.root / "existing"
        source.write_text("new")
        target.write_text("preserved")
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.publish(source, target)
        self.assertEqual(target.read_text(), "preserved")

    def test_backup_refuses_existing_output_before_database_access(self):
        path = self.root / "existing.dump"
        path.write_bytes(b"preserved")
        with patch.object(maintenance, "connect") as connect:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.backup_database(self.parameters, path)
            connect.assert_not_called()
        self.assertEqual(path.read_bytes(), b"preserved")

    def test_invalid_checksum_never_starts_restore(self):
        path, _ = self.backup()
        path.write_bytes(b"corrupt")
        with patch.object(maintenance, "connect") as connect:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.verify_backup(path, {**self.parameters, "dbname": "postgres"})
            connect.assert_not_called()

    def test_restore_rejects_remote_target_before_connection(self):
        path, _ = self.backup()
        with patch.object(maintenance, "connect") as connect:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.verify_backup(path, {**self.parameters, "host": "db.example.invalid"})
            connect.assert_not_called()

    def test_restore_rejects_source_database_before_connection(self):
        path, _ = self.backup()
        with patch.object(maintenance, "connect") as connect:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.verify_backup(path, self.parameters)
            connect.assert_not_called()

    def test_restore_failure_drops_only_generated_database(self):
        path, _ = self.backup()
        admin = unittest.mock.MagicMock()
        admin.info.server_version = 170000
        admin.__enter__.return_value = admin
        with patch.object(maintenance, "connect", return_value=admin), \
                patch.object(maintenance, "pg_tool", side_effect=maintenance.MaintenanceError("restore failed")):
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.verify_backup(path, {**self.parameters, "dbname": "postgres"})
        commands = [str(x.args[0]) for x in admin.execute.call_args_list]
        self.assertEqual(len(commands), 3)
        self.assertIn("CREATE DATABASE", commands[0])
        self.assertIn("DROP DATABASE", commands[-1])
        self.assertIn("petnote_verify_", commands[-1])
        self.assertFalse(maintenance.proof_path(path).exists())

    def test_migration_requires_explicit_maintenance_confirmation(self):
        with patch.object(maintenance, "read_backup") as read:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.migrate_database(self.parameters, self.root / "missing", False)
            read.assert_not_called()

    def test_stale_verified_backup_is_rejected_before_database_access(self):
        path, metadata = self.backup()
        maintenance.proof_path(path).write_text(json.dumps({
            "sha256": metadata["sha256"], "signature": metadata["signature"],
            "isolated_database_removed": True}), encoding="utf8")
        with patch.object(maintenance, "connect") as connect:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.migrate_database(self.parameters, path, True)
            connect.assert_not_called()

    def test_libpq_environment_cannot_redirect_a_loopback_connection(self):
        os.environ.update(PGHOSTADDR="192.0.2.17", PGSERVICE="other",
                          PGOPTIONS="-c search_path=isolated_probe")
        observed = {}
        def fake_connect(**kwargs):
            observed.update({k: v for k, v in os.environ.items() if k.startswith("PG")})
            return object()
        with patch.object(maintenance.psycopg, "connect", side_effect=fake_connect):
            maintenance.connect(self.parameters)
        self.assertEqual(observed, {})
        self.assertEqual(os.environ["PGHOSTADDR"], "192.0.2.17")

    def test_remote_docker_is_rejected_before_credentials_are_sent(self):
        os.environ["DOCKER_HOST"] = "tcp://192.0.2.17:2375"
        with patch.object(maintenance.shutil, "which", side_effect=lambda name: "docker" if name == "docker" else None), \
                patch.object(maintenance.subprocess, "run") as run:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.pg_tool("pg_dump", self.parameters, [], major=17)
            run.assert_not_called()

    def test_native_client_major_must_match_archive_server_major(self):
        for native_major, expected_program in ((17, "pg_dump"), (18, "docker")):
            outputs = [
                SimpleNamespace(returncode=0, stdout=f"pg_dump (PostgreSQL) {native_major}.1".encode()),
                SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
            ]
            if native_major != 17:
                outputs.insert(1, SimpleNamespace(returncode=0, stdout=b"Ubuntu 24.04", stderr=b""))
            with self.subTest(major=native_major), \
                    patch.object(maintenance.sys, "platform", "linux"), \
                    patch.object(maintenance.shutil, "which", return_value="pg_dump"), \
                    patch.object(maintenance, "local_postgres_image", return_value=("docker", {}, "postgres:17")), \
                    patch.object(maintenance.subprocess, "run", side_effect=outputs) as run:
                maintenance.pg_tool("pg_dump", self.parameters, ["--format=custom"], major=17)
                command = run.call_args_list[-1].args[0]
                self.assertEqual(command[0], expected_program)
                self.assertNotIn(self.parameters["password"], command)

    def test_linux_loopback_client_preserves_private_binding(self):
        output = SimpleNamespace(returncode=0, stdout=b"Ubuntu 24.04", stderr=b"")
        with patch.object(maintenance.shutil, "which", return_value=None), \
                patch.object(maintenance, "local_postgres_image", return_value=("docker", {}, "postgres:17")), \
                patch.object(maintenance.sys, "platform", "linux"), \
                patch.object(maintenance.subprocess, "run", return_value=output) as run:
            maintenance.pg_tool("pg_dump", self.parameters, ["--format=custom"], major=17)
        command = run.call_args.args[0]
        self.assertIn("--network", command)
        self.assertEqual(command[command.index("--network") + 1], "host")
        self.assertEqual(run.call_args.kwargs["env"]["PGHOST"], "127.0.0.1")
        self.assertEqual(run.call_args.kwargs["env"]["PGPORT"], self.parameters["port"])

    def test_linux_desktop_uses_desktop_gateway_without_host_mode(self):
        output = SimpleNamespace(returncode=0, stdout=b"Docker Desktop", stderr=b"")
        with patch.object(maintenance.shutil, "which", return_value=None), \
                patch.object(maintenance, "local_postgres_image", return_value=("docker", {}, "postgres:17")), \
                patch.object(maintenance.sys, "platform", "linux"), \
                patch.object(maintenance.subprocess, "run", return_value=output) as run:
            maintenance.pg_tool("pg_dump", self.parameters, ["--format=custom"], major=17)
        self.assertNotIn("--network", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"]["PGHOST"], "host.docker.internal")

    def test_partial_container_creation_is_cleaned_by_verified_label(self):
        path, _ = self.backup()
        nonce = "a" * 24
        info = [{"Config": {"Labels": {"petnote.verify": nonce}}}]
        responses = [
            SimpleNamespace(returncode=1, stdout=b"", stderr=b"failed"),
            SimpleNamespace(returncode=0, stdout=json.dumps(info).encode(), stderr=b""),
            SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
        ]
        with patch.object(maintenance, "local_postgres_image", return_value=("docker", {}, "postgres:17")), \
                patch.object(maintenance.secrets, "token_hex", return_value=nonce), \
                patch.object(maintenance.subprocess, "run", side_effect=responses) as run:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.verify_in_owned_container(path)
        self.assertEqual(run.call_args_list[-1].args[0][1:4], ["rm", "--force", "--volumes"])

    def test_foreign_container_is_never_removed_after_run_failure(self):
        path, _ = self.backup()
        responses = [
            SimpleNamespace(returncode=1, stdout=b"", stderr=b"failed"),
            SimpleNamespace(returncode=0, stdout=b'[{"Config":{"Labels":{"petnote.verify":"different"}}}]', stderr=b""),
        ]
        with patch.object(maintenance, "local_postgres_image", return_value=("docker", {}, "postgres:17")), \
                patch.object(maintenance.secrets, "token_hex", return_value="a" * 24), \
                patch.object(maintenance.subprocess, "run", side_effect=responses) as run:
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.verify_in_owned_container(path)
        self.assertFalse(any(call.args[0][1] == "rm" for call in run.call_args_list))

    def test_cli_never_echoes_database_exception_or_credentials(self):
        os.environ[maintenance.MAINTENANCE_ENV] = "postgresql://operator:synthetic-only@localhost/app"
        output = io.StringIO()
        with patch.object(maintenance, "inspect_database", side_effect=RuntimeError("private-connection-value")), \
                contextlib.redirect_stderr(output), self.assertRaises(SystemExit) as error:
            maintenance.main(["inspect"])
        self.assertEqual(error.exception.code, 1)
        self.assertNotIn("private-connection-value", output.getvalue())
        self.assertNotIn("synthetic-only", output.getvalue())
        self.assertIn("maintenance failed", output.getvalue())


if __name__ == "__main__":
    unittest.main()
