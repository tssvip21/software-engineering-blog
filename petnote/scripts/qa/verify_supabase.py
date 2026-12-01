"""Exercise maintenance and runtime privileges on disposable local PostgreSQL."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import threading
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deploy import supabase as operations


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "tmp/supabase-maintenance.json")
    parser.add_argument("--postgres-major", type=int, choices=(16, 17), default=16)
    args = parser.parse_args(argv)
    report = {"started_utc": datetime.now(timezone.utc).isoformat(), "server_major": args.postgres_major,
              "checks": [], "status": "running"}
    docker, environment, image = operations.local_postgres_image(args.postgres_major)
    nonce = secrets.token_hex(12)
    name = "petnote-maintenance-qa-" + nonce
    password = secrets.token_urlsafe(40)
    runtime_password = secrets.token_urlsafe(40)
    environment["POSTGRES_PASSWORD"] = password
    created = False
    attempted = False

    def check(label, condition):
        report["checks"].append({"name": label, "passed": bool(condition)})
        if not condition:
            raise AssertionError(label)

    def docker_command(*arguments):
        result = subprocess.run([docker, *arguments], env=environment, capture_output=True, timeout=90)
        if result.returncode:
            raise RuntimeError("Isolated Docker operation failed.")
        return result.stdout

    try:
        attempted = True
        docker_command("run", "--detach", "--pull", "never", "--name", name,
                       "--label", "petnote.maintenance-qa=" + nonce, "--publish", "127.0.0.1::5432",
                       "--env", "POSTGRES_PASSWORD", image)
        created = True
        info = json.loads(docker_command("inspect", name))[0]
        port = int(info["NetworkSettings"]["Ports"]["5432/tcp"][0]["HostPort"])
        admin = {"host": "127.0.0.1", "port": str(port), "user": "postgres", "password": password,
                 "dbname": "postgres", "sslmode": "disable", "connect_timeout": "2"}
        for attempt in range(30):
            try:
                connection = operations.connect(admin, autocommit=True)
                break
            except psycopg.Error:
                if attempt == 29:
                    raise
                time.sleep(1)
        with connection:
            connection.execute(sql.SQL("CREATE ROLE operator LOGIN CREATEDB CREATEROLE PASSWORD {}").format(
                sql.Literal(connection.pgconn.encrypt_password(
                    password.encode(), b"operator", algorithm=b"scram-sha-256").decode())))
            connection.execute("CREATE ROLE anon")
            connection.execute("CREATE ROLE authenticated")
            connection.execute("CREATE DATABASE application OWNER operator")
        source = {**admin, "user": "operator", "dbname": "application"}
        with operations.connect(source) as connection:
            connection.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon,authenticated")
        child = {**environment,
                 operations.MAINTENANCE_ENV: f"postgresql://operator:{password}@127.0.0.1:{port}/application?sslmode=disable",
                 "PETNOTE_RUNTIME_PASSWORD": runtime_password,
                 "PGHOSTADDR": "192.0.2.17", "PGOPTIONS": "-c search_path=isolated_probe",
                 "PGSERVICE": "nonexistent_probe"}

        def cli(*arguments, expected=0):
            result = subprocess.run([sys.executable, "-X", "utf8", ROOT / "deploy/supabase.py", *arguments],
                                    cwd=ROOT, env=child, capture_output=True, timeout=300)
            check(arguments[0] + "_exit_" + str(expected), result.returncode == expected)
            check(arguments[0] + "_redacted", password.encode() not in result.stdout + result.stderr
                  and runtime_password.encode() not in result.stdout + result.stderr)
            return json.loads(result.stdout) if not expected else None

        with tempfile.TemporaryDirectory(prefix="petnote-maintenance-qa-") as folder:
            folder = Path(folder)
            operations.protected(folder)
            if sys.platform.startswith("linux"):
                # Force the real Docker client route even if the runner has pg_dump.
                binaries = folder / "client-bin"
                binaries.mkdir()
                os.symlink(shutil.which("docker"), binaries / "docker")
                child["PATH"] = str(binaries)
                check("linux_docker_client_fallback_forced",
                      shutil.which("pg_dump", path=child["PATH"]) is None
                      and shutil.which("docker", path=child["PATH"]) is not None)
            state = cli("inspect")
            check("empty_installation", state["applied_migrations"] == [])
            first = folder / "empty.dump"
            cli("backup", "--output", str(first))
            first_restore = cli("verify-backup", "--backup", str(first))
            check("fresh_restore_cluster_removed", first_restore["isolated_container_removed"])
            installed = cli("migrate", "--backup", str(first), "--confirm-maintenance")
            check("initial_migrations", installed["applied"] >= 24)
            check("new_tables_api_protected", installed["data_api"] == "protected")
            grants = cli("inspect")["data_api_public_table_grants"]
            check("new_tables_have_no_api_table_management_grants", set(grants) == {"anon", "authenticated"}
                  and all(row["tables_checked"] > 0 and row["truncate"] == row["references"] == row["trigger"] == 0
                          for row in grants.values()))
            cli("migrate", "--backup", str(first), "--confirm-maintenance", expected=1)
            with operations.connect(source) as connection:
                connection.execute("CREATE TABLE qa_entity (id bigserial PRIMARY KEY, removed text, label text NOT NULL)")
                connection.execute("ALTER TABLE qa_entity DROP COLUMN removed")
                connection.execute("""CREATE TABLE qa_record (id bigserial PRIMARY KEY,
                    entity_id bigint NOT NULL REFERENCES qa_entity(id), payload jsonb NOT NULL)""")
                connection.execute("INSERT INTO qa_entity(label) VALUES (%s),(%s)", ["synthetic dog", "synthetic cat"])
                connection.execute("INSERT INTO qa_record(entity_id,payload) VALUES(1,%s::jsonb),(2,%s::jsonb)",
                                   ['{"meal":3,"grams":35,"note":"합성 기록"}', '{"meal":2,"grams":22,"missing":null}'])
                check("reference_data_seeded", connection.execute("SELECT count(*) FROM care_reference").fetchone()[0] == 2)
                check("deleted_physical_column_case", connection.execute("""SELECT max(attnum)>count(*)
                    FROM pg_attribute WHERE attrelid='qa_entity'::regclass AND attnum>0 AND NOT attisdropped""").fetchone()[0])
            # The two QA tables inherit the fixture's default privileges. Inspect only metadata.
            grants = cli("inspect")["data_api_public_table_grants"]
            check("existing_table_management_grants_visible", set(grants) == {"anon", "authenticated"}
                  and all(row["truncate"] == row["references"] == row["trigger"] == 2 for row in grants.values()))
            operations.configure_django(source)
            from django.contrib.auth import get_user_model
            from django.db import connections
            from care.management.commands.check_data_api_protection import application_tables, inspect_protection
            from care.management.commands.check_runtime_database_role import inspect_runtime_role
            get_user_model().objects.create_user(username="backup-synthetic", password=password)
            connections.close_all()
            full = folder / "application.dump"
            backed = cli("backup", "--output", str(full))
            restored = cli("verify-backup", "--backup", str(full))
            check("rows_schema_and_deleted_column_roundtrip", backed["tables"] == restored["tables"]
                  and backed["rows"] == restored["rows"] and backed["tables"] >= 34 and backed["rows"] > 20)
            upgraded = cli("migrate", "--backup", str(full), "--confirm-maintenance")
            check("current_version_upgrade", upgraded["applied"] == 0)

            configured = cli("configure-runtime-role", "--backup", str(full), "--confirm-maintenance")
            check("runtime_grants_exact_application_set", configured["tables"] == len(application_tables()))
            runtime = {**source, "user": "petnote_runtime", "password": runtime_password}
            runtime_settings = {**connections.databases["default"], "USER": "petnote_runtime",
                                "PASSWORD": runtime_password}
            connections.databases["runtime"] = runtime_settings
            check("runtime_administrative_guard", inspect_runtime_role(connections["runtime"]).status == "restricted")
            check("data_api_roles_remain_protected", inspect_protection(connections["default"]).status == "protected")
            with operations.connect(runtime) as connection:
                before = connection.execute("SELECT count(*) FROM auth_user").fetchone()[0]
                check("runtime_rls_reads_existing_records", before == 1)
                row = connection.execute("""INSERT INTO auth_user
                    (password,is_superuser,username,first_name,last_name,email,is_staff,is_active,date_joined)
                    VALUES ('!',false,'runtime-synthetic','','','',false,true,now()) RETURNING id""").fetchone()[0]
                connection.execute("UPDATE auth_user SET first_name='synthetic' WHERE id=%s", [row])
                check("runtime_insert_update_and_sequence", connection.execute(
                    "SELECT first_name FROM auth_user WHERE id=%s", [row]).fetchone()[0] == "synthetic")
                connection.execute("DELETE FROM auth_user WHERE id=%s", [row])
                check("runtime_delete", connection.execute("SELECT count(*) FROM auth_user").fetchone()[0] == before)
                connection.rollback()
            denials = (
                ("create_table", "CREATE TABLE public.runtime_forbidden(id integer)"),
                ("alter_table", "ALTER TABLE public.auth_user ADD COLUMN runtime_forbidden integer"),
                ("truncate", "TRUNCATE public.auth_user CASCADE"),
                ("create_schema", "CREATE SCHEMA runtime_forbidden"),
                ("create_database", "CREATE DATABASE runtime_forbidden"),
                ("create_role", "CREATE ROLE runtime_forbidden"),
                ("set_maintenance_role", "SET ROLE operator"),
                ("unrelated_table", "SELECT * FROM qa_record"),
            )
            for label, statement in denials:
                with operations.connect(runtime, autocommit=True) as connection:
                    try:
                        connection.execute(statement)
                        denied = False
                    except psycopg.Error as error:
                        denied = error.sqlstate == "42501"
                    check("runtime_denies_" + label, denied)
            with operations.connect(admin, autocommit=True) as connection:
                connection.execute("GRANT pg_read_all_data TO petnote_runtime")
            check("predefined_privileged_membership_rejected",
                  inspect_runtime_role(connections["runtime"]).status == "privileged")
            with operations.connect(admin, autocommit=True) as connection:
                connection.execute("REVOKE pg_read_all_data FROM petnote_runtime")
            check("membership_removal_restores_guard",
                  inspect_runtime_role(connections["runtime"]).status == "restricted")
            with operations.connect({**admin, "dbname": "application"}, autocommit=True) as connection:
                connection.execute("CREATE TABLE public.qa_owned_probe(id integer)")
                connection.execute("ALTER TABLE public.qa_owned_probe OWNER TO petnote_runtime")
            check("object_owner_rejected", inspect_runtime_role(connections["runtime"]).status == "privileged")
            with operations.connect({**admin, "dbname": "application"}, autocommit=True) as connection:
                connection.execute("DROP TABLE public.qa_owned_probe")
            check("ownership_removal_restores_guard",
                  inspect_runtime_role(connections["runtime"]).status == "restricted")
            connections.close_all()
            protected_backup = folder / "runtime-policies.dump"
            cli("backup", "--output", str(protected_backup))
            policy_restore = cli("verify-backup", "--backup", str(protected_backup))
            check("role_policies_restore_on_separate_fresh_cluster", policy_restore["temporary_roles_removed"] == 1
                  and policy_restore["isolated_container_removed"])
            cli("migrate", "--backup", str(protected_backup), "--confirm-maintenance")
            check("migration_refresh_preserves_runtime_access",
                  inspect_runtime_role(connections["runtime"]).status == "restricted")
            metadata = json.loads(operations.metadata_path(protected_backup).read_text(encoding="utf8"))
            ready = threading.Event()
            def writer():
                with operations.connect(runtime) as writing:
                    writing.execute("SET LOCAL statement_timeout='5s'")
                    ready.set()
                    writing.execute("UPDATE auth_user SET first_name='concurrent' WHERE username='backup-synthetic'")
                    writing.rollback()
                return True
            with ThreadPoolExecutor(max_workers=1) as executor:
                with operations.connect(source) as held:
                    operations.lock_backup_state(held.cursor(), metadata)
                    pending = executor.submit(writer)
                    check("concurrent_writer_started", ready.wait(5))
                    time.sleep(0.2)
                    check("snapshot_lock_blocks_concurrent_writes", not pending.done())
                check("concurrent_writer_resumes_after_unlock", pending.result(timeout=10))
            with operations.connect(source) as connection:
                connection.execute("UPDATE qa_entity SET label='changed' WHERE id=1")
            cli("migrate", "--backup", str(protected_backup), "--confirm-maintenance", expected=1)
            with operations.connect(source) as connection:
                connection.execute("UPDATE qa_entity SET label='synthetic dog' WHERE id=1")
            # Check the inherited-CREATE failure inside the application's database.
            with operations.connect(source) as connection:
                connection.execute("GRANT CREATE ON SCHEMA public TO PUBLIC")
            check("schema_create_rejected", inspect_runtime_role(connections["runtime"]).status == "privileged")
            cli("configure-runtime-role", "--backup", str(protected_backup), "--confirm-maintenance",
                "--role", "petnote_runtime_blocked", expected=1)
            with operations.connect(source) as connection:
                check("failed_role_configuration_rolled_back",
                      connection.execute("SELECT 1 FROM pg_roles WHERE rolname='petnote_runtime_blocked'").fetchone() is None)
                connection.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            check("schema_create_removal_restores_guard",
                  inspect_runtime_role(connections["runtime"]).status == "restricted")
            broken = folder / "damaged.dump"
            broken.write_bytes(b"invalid custom archive")
            metadata = json.loads(operations.metadata_path(protected_backup).read_text(encoding="utf8"))
            metadata["sha256"] = operations.digest(broken)
            operations.metadata_path(broken).write_text(json.dumps(metadata), encoding="utf8")
            cli("verify-backup", "--backup", str(broken), expected=1)
            check("damaged_restore_has_no_success_receipt", not operations.proof_path(broken).exists())
            with operations.connect(source) as connection:
                check("source_records_preserved", connection.execute("SELECT count(*) FROM qa_record").fetchone()[0] == 2)
                check("source_login_record_preserved", connection.execute(
                    "SELECT count(*) FROM auth_user WHERE username='backup-synthetic'").fetchone()[0] == 1)
            connections.close_all()
        report["status"] = "passed"
    except Exception as error:
        report["status"] = "failed"
        report["failure_type"] = type(error).__name__
    finally:
        if attempted:
            try:
                found = subprocess.run([docker, "inspect", name], env=environment, capture_output=True, timeout=30)
                if not found.returncode:
                    info = json.loads(found.stdout)[0]
                    if info["Config"]["Labels"].get("petnote.maintenance-qa") != nonce:
                        raise RuntimeError("Ownership changed.")
                    docker_command("rm", "--force", "--volumes", name)
                    report["source_container_removed"] = True
                elif created:
                    raise RuntimeError("Cleanup could not be confirmed.")
            except Exception:
                report["status"] = "failed"
                report["source_container_removed"] = False
        report["ended_utc"] = datetime.now(timezone.utc).isoformat()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    print(json.dumps({"status": report["status"], "checks": len(report["checks"]),
                      "passed": sum(item["passed"] for item in report["checks"])}))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
