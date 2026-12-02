"""PostgreSQL maintenance for the hosted application, with private verified backups."""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
MAINTENANCE_ENV = "PETNOTE_MAINTENANCE_DATABASE_URL"
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*\Z")
VERSION = 1


class MaintenanceError(RuntimeError):
    """Only fixed messages cross the command boundary."""


def connection_parameters(variable):
    if not ENV_NAME.fullmatch(variable):
        raise MaintenanceError("Use an environment variable name, not a connection URL.")
    value = os.environ.get(variable, "")
    if not value.startswith(("postgres://", "postgresql://")):
        raise MaintenanceError("The maintenance connection environment variable is missing or invalid.")
    try:
        result = conninfo_to_dict(value)
        allowed = {"host", "port", "dbname", "user", "password", "sslmode", "connect_timeout"}
        if set(result) - allowed:
            raise ValueError
        host = result.get("host", "")
        if not host or any(c in host for c in ",/\\ \t\r\n"):
            raise ValueError
        port = int(result.get("port", "5432"))
        if not 1 <= port <= 65535 or port == 6543:
            raise ValueError
        if not result.get("dbname") or not result.get("user") or not result.get("password"):
            raise ValueError
        if any("\x00" in str(v) for v in result.values()):
            raise ValueError
        mode = result.get("sslmode", "prefer" if is_loopback(host) else "require")
        if mode not in {"require", "verify-ca", "verify-full"} and not is_loopback(host):
            raise ValueError
        result.update(port=str(port), sslmode=mode, connect_timeout="10")
        return result
    except (ValueError, psycopg.Error):
        raise MaintenanceError("Use a PostgreSQL session connection with TLS; transaction port 6543 is not supported.") from None


def is_loopback(host):
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def identity(parameters):
    fields = [parameters["host"].lower(), parameters["port"], parameters["dbname"], parameters["user"]]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def protected(path):
    path = Path(path)
    if os.name == "nt":
        who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, check=True)
        rows = list(csv.reader(io.StringIO(who.stdout.decode("utf8", errors="replace"))))
        sid = next((cell for row in rows for cell in row if re.fullmatch(r"S-\d+(?:-\d+)+", cell)), None)
        if not sid:
            raise MaintenanceError("Could not establish private backup permissions.")
        result = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
                                capture_output=True)
        if result.returncode:
            raise MaintenanceError("Could not establish private backup permissions.")
    else:
        path.chmod(0o700 if path.is_dir() else 0o600)


def publish(source, destination):
    """Hard-link publication fails atomically if another writer created the target."""
    try:
        os.link(source, destination)
    except FileExistsError:
        raise MaintenanceError("The requested output already exists; choose a new backup path.") from None


def write_private_json(path, data):
    path = Path(path)
    with tempfile.TemporaryDirectory(prefix=".petnote-", dir=path.parent) as folder:
        protected(folder)
        temporary = Path(folder) / "metadata.json"
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
        protected(temporary)
        publish(temporary, path)


@contextlib.contextmanager
def clean_pg_environment():
    # This command is a single-process operator tool. Ambient libpq options must
    # not redirect a validated loopback connection or change its session behavior.
    inherited = {k: v for k, v in os.environ.items() if k.upper().startswith("PG")}
    for key in inherited:
        del os.environ[key]
    try:
        yield
    finally:
        os.environ.update(inherited)


def connect(parameters, *, autocommit=False):
    with clean_pg_environment():
        return psycopg.connect(**parameters, autocommit=autocommit, prepare_threshold=None)


def start_readonly(connection):
    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    connection.execute("SET LOCAL statement_timeout = '120s'")
    connection.execute("SET LOCAL lock_timeout = '10s'")
    connection.execute("SET LOCAL TIME ZONE 'UTC'")
    connection.execute("SET LOCAL row_security = off")


def migration_state(connection):
    if connection.execute("SELECT to_regclass('public.django_migrations')").fetchone()[0] is None:
        return []
    return [list(row) for row in connection.execute(
        "SELECT app,name FROM public.django_migrations ORDER BY app,name").fetchall()]


def database_signature(connection):
    tables = connection.execute("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND NOT c.relispartition ORDER BY c.relname
    """).fetchall()
    rows = {}
    for (name,) in tables:
        query = sql.SQL("""
            SELECT count(*),
              COALESCE(sum(('x'||substr(md5(to_jsonb(t)::text),1,16))::bit(64)::bigint::numeric),0)::text,
              COALESCE(sum(('x'||substr(md5(to_jsonb(t)::text),17,16))::bit(64)::bigint::numeric),0)::text
            FROM public.{} t
        """).format(sql.Identifier(name))
        rows[name] = list(connection.execute(query).fetchone())
    columns = connection.execute("""
        SELECT c.relname,row_number() OVER (PARTITION BY c.oid ORDER BY a.attnum),
               a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,
               COALESCE(pg_get_expr(d.adbin,d.adrelid),'')
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=c.oid
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
        ORDER BY c.relname,a.attnum
    """).fetchall()
    constraints = connection.execute("""
        SELECT c.relname,k.conname,pg_get_constraintdef(k.oid)
        FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' ORDER BY c.relname,k.conname
    """).fetchall()
    # Sequence state may advance independently of a consistent table snapshot.
    # It is restored by pg_dump; row/schema signatures avoid a false mismatch.
    security = connection.execute("""
        SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p') ORDER BY c.relname
    """).fetchall()
    policies = connection.execute("""
        SELECT c.relname,p.polname,p.polpermissive,p.polcmd,
          ARRAY(SELECT CASE WHEN granted.role_id=0 THEN 'PUBLIC' ELSE r.rolname::text END
                FROM unnest(p.polroles) granted(role_id)
                LEFT JOIN pg_roles r ON r.oid=granted.role_id ORDER BY 1),
          pg_get_expr(p.polqual,p.polrelid),pg_get_expr(p.polwithcheck,p.polrelid)
        FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' ORDER BY c.relname,p.polname
    """).fetchall()
    body = {"tables": rows, "columns": columns, "constraints": constraints,
            "row_security": security, "policies": policies}
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True).encode()
    return {"tables": len(rows), "rows": sum(v[0] for v in rows.values()),
            "sha256": hashlib.sha256(encoded).hexdigest()}


def inspect_database(parameters):
    with connect(parameters) as connection:
        start_readonly(connection)
        role = connection.execute("""SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls
            FROM pg_roles WHERE rolname=current_user""").fetchone()
        ssl = connection.execute("SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()").fetchone()
        result = {"status": "inspected", "server_major": connection.info.server_version // 10000,
                  "source_identity": identity(parameters), "tls": bool(ssl and ssl[0]),
                  "role_capabilities": dict(zip(
                      ("superuser", "create_database", "create_role", "replication", "bypass_rls"), role)),
                  "applied_migrations": migration_state(connection)}
        # Metadata only. These privileges need a separate review from row policies.
        grants = connection.execute("""
            WITH public_tables AS (
                SELECT c.oid FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
            )
            SELECT r.rolname, count(t.oid) AS tables_checked,
                   count(t.oid) FILTER (WHERE pg_catalog.has_table_privilege(r.oid, t.oid, 'TRUNCATE')) AS can_truncate,
                   count(t.oid) FILTER (WHERE pg_catalog.has_any_column_privilege(r.oid, t.oid, 'REFERENCES')) AS can_reference,
                   count(t.oid) FILTER (WHERE pg_catalog.has_table_privilege(r.oid, t.oid, 'TRIGGER')) AS can_trigger
            FROM pg_catalog.pg_roles r LEFT JOIN public_tables t ON true
            WHERE r.rolname IN ('anon', 'authenticated') GROUP BY r.oid, r.rolname ORDER BY r.rolname
        """).fetchall()
        result["data_api_public_table_grants"] = {
            name: {"tables_checked": total, "truncate": truncate, "references": references, "trigger": trigger}
            for name, total, truncate, references, trigger in grants
        }
        try:
            with connection.transaction():
                cron = connection.execute("SELECT to_regclass('cron.job')").fetchone()[0]
                jobs = connection.execute("""SELECT active,schedule FROM cron.job
                    WHERE jobname='petnote_automatic_records'""").fetchall() if cron else []
                result["scheduler"] = {"visible": True, "jobs": len(jobs),
                                       "active": len(jobs) == 1 and jobs[0][0],
                                       "every_minute": len(jobs) == 1 and jobs[0][1] == "* * * * *"}
        except psycopg.Error:
            result["scheduler"] = {"visible": False}
        return result


def plan_data_api_grants(parameters, output, operator=None):
    from deploy.data_api_acl import inventory_sql, plan_sql
    configure_django(parameters)
    from care.management.commands.check_data_api_protection import application_tables
    tables = application_tables()
    with connect(parameters) as connection:
        start_readonly(connection)
        operator = operator or connection.execute("SELECT current_user").fetchone()[0]
        state = connection.execute(inventory_sql(tables)).fetchone()[0]
    try:
        forward, rollback = plan_sql(tables, state, operator)
    except ValueError as error:
        raise MaintenanceError(str(error)) from None
    directory = Path(output)
    directory.mkdir(mode=0o700, exist_ok=False)
    protected(directory)
    for name, content in (("reduce.sql", forward), ("restore-grants.sql", rollback)):
        with (directory / name).open("x", encoding="utf-8") as stream:
            stream.write(content)
        protected(directory / name)
    return {"status": "planned", "tables": len(tables), "direct_grants": len(state["grants"]),
            "schema_default_privileges_changed": False}


def local_postgres_image(major):
    from scripts.local_compose import LocalComposeError, local_docker_environment
    docker = shutil.which("docker")
    if not docker:
        raise MaintenanceError("A local Docker daemon is required for isolated restore verification.")
    try:
        env = local_docker_environment(docker)
    except LocalComposeError:
        raise MaintenanceError("PostgreSQL maintenance requires a local Docker daemon.") from None
    candidates = []
    dockerfile = ROOT / "deploy/docker/postgres.Dockerfile"
    if dockerfile.is_file():
        candidates = re.findall(r"(?m)^FROM (postgres:" + str(major) +
                                r"-bookworm@sha256:[0-9a-f]{64})\b", dockerfile.read_text(encoding="utf8"))
    candidates.extend((f"postgres:{major}-bookworm", f"postgres:{major}", f"postgres:{major}-alpine"))
    for image in dict.fromkeys(candidates):
        result = subprocess.run([docker, "image", "inspect", image], capture_output=True, env=env, timeout=15)
        if not result.returncode:
            return docker, env, image
    raise MaintenanceError("The matching PostgreSQL Docker image is unavailable; prepare it before maintenance.")


def pg_tool(name, parameters, arguments, *, major, stdout=None, stdin=None):
    executable = shutil.which(name)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    mapping = {"host": "PGHOST", "port": "PGPORT", "dbname": "PGDATABASE", "user": "PGUSER",
               "password": "PGPASSWORD", "sslmode": "PGSSLMODE", "connect_timeout": "PGCONNECT_TIMEOUT"}
    env.update({mapping[k]: str(v) for k, v in parameters.items()})
    env["PGTZ"] = "UTC"
    if executable:
        version = subprocess.run([executable, "--version"], env=env, capture_output=True, timeout=15)
        found = re.search(rb"\(PostgreSQL\)\s+(\d+)", version.stdout)
        if version.returncode or not found or int(found.group(1)) != major:
            executable = None
    if executable:
        command = [executable, *arguments]
    else:
        docker, docker_env, image = local_postgres_image(major)
        env = {**{k: v for k, v in docker_env.items() if not k.upper().startswith("PG")},
               **{k: v for k, v in env.items() if k.startswith("PG")}}
        linux_loopback = False
        if sys.platform.startswith("linux") and is_loopback(parameters["host"]):
            system = subprocess.run([docker, "info", "--format", "{{.OperatingSystem}}"],
                                    env=docker_env, capture_output=True, timeout=15)
            operating_system = system.stdout.decode("utf8", errors="replace").strip().lower()
            if system.returncode or not operating_system:
                raise MaintenanceError("Could not verify the local Docker network mode.")
            linux_loopback = "docker desktop" not in operating_system
        if is_loopback(parameters["host"]) and not linux_loopback:
            env["PGHOST"] = "host.docker.internal"
        command = [docker, "run", "--rm", "-i", "--pull", "never", "--read-only",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "--user", "65534:65534"]
        if linux_loopback:
            # A Linux bridge gateway cannot reach a port bound only to host loopback.
            command += ["--network", "host"]
        else:
            command += ["--add-host", "host.docker.internal:host-gateway"]
        for key in mapping.values():
            if key in env:
                command += ["--env", key]
        command += ["--env", "PGTZ", image, name, *arguments]
    result = subprocess.run(command, env=env, stdin=stdin or subprocess.DEVNULL,
                            stdout=stdout or subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
    if result.returncode:
        raise MaintenanceError("The PostgreSQL client operation failed; no credentials or raw database diagnostics were logged.")


def metadata_path(backup):
    return Path(str(backup) + ".json")


def proof_path(backup):
    return Path(str(backup) + ".verified.json")


def backup_database(parameters, destination):
    destination = Path(destination).absolute()
    sidecar = metadata_path(destination)
    if destination.exists() or sidecar.exists():
        raise MaintenanceError("The requested output already exists; choose a new backup path.")
    if not destination.parent.is_dir():
        raise MaintenanceError("Create the backup destination directory first.")
    with tempfile.TemporaryDirectory(prefix=".petnote-", dir=destination.parent) as folder:
        protected(folder)
        temporary = Path(folder) / "backup.dump"
        with connect(parameters) as connection:
            start_readonly(connection)
            major = connection.info.server_version // 10000
            snapshot = connection.execute("SELECT pg_export_snapshot()").fetchone()[0]
            signature = database_signature(connection)
            applied = migration_state(connection)
            policy_roles = [row[0] for row in connection.execute("""
                SELECT DISTINCT r.rolname FROM pg_policy p
                JOIN pg_class c ON c.oid=p.polrelid JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=ANY(p.polroles)
                WHERE n.nspname='public' ORDER BY r.rolname
            """).fetchall()]
            with temporary.open("xb") as stream:
                protected(temporary)
                pg_tool("pg_dump", parameters,
                        ["--format=custom", "--no-owner", "--no-privileges", "--no-publications",
                         "--no-subscriptions", "--schema=public", "--lock-wait-timeout=30000",
                         "--snapshot=" + snapshot], major=major, stdout=stream)
                stream.flush()
                os.fsync(stream.fileno())
        metadata = {"format": VERSION, "scope": "public", "created_utc": datetime.now(timezone.utc).isoformat(),
                    "source_identity": identity(parameters), "server_major": major,
                    "sha256": digest(temporary), "signature": signature, "applied_migrations": applied,
                    "policy_roles": policy_roles, "acl_scope": "excluded; runtime grants are configured separately"}
        manifest = Path(folder) / "metadata.json"
        manifest.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf8")
        protected(manifest)
        publish(temporary, destination)
        try:
            publish(manifest, sidecar)
        except Exception:
            destination.unlink()
            raise
    return {"status": "backed_up", "scope": "public", "sha256": metadata["sha256"],
            "tables": signature["tables"], "rows": signature["rows"]}


def read_backup(path):
    path = Path(path).absolute()
    if path.is_symlink() or metadata_path(path).is_symlink():
        raise MaintenanceError("Backup inputs must be regular files.")
    try:
        metadata = json.loads(metadata_path(path).read_text(encoding="utf8"))
        valid = (metadata["format"] == VERSION and metadata["scope"] == "public"
                 and isinstance(metadata["signature"], dict)
                 and metadata["sha256"] == digest(path))
        if not valid:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise MaintenanceError("Backup metadata or checksum validation failed.") from None
    return path, metadata


def verify_backup(backup, parameters):
    path, metadata = read_backup(backup)
    if not is_loopback(parameters["host"]):
        raise MaintenanceError("Restore verification is allowed only on an explicitly configured loopback PostgreSQL server.")
    if identity(parameters) == metadata["source_identity"]:
        raise MaintenanceError("Use a different maintenance database for restore verification.")
    if proof_path(path).exists():
        raise MaintenanceError("This backup already has a verification receipt; use a new backup for a new run.")
    roles = metadata.get("policy_roles", [])
    if (not isinstance(roles, list) or len(roles) > 128
            or any(not isinstance(role, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", role) for role in roles)):
        raise MaintenanceError("The backup policy role metadata is invalid.")
    name = "petnote_verify_" + secrets.token_hex(12)
    created = False
    created_roles = []
    marker = "PetNote isolated restore " + name
    signature = None
    with connect(parameters, autocommit=True) as admin:
        if admin.info.server_version // 10000 < metadata["server_major"]:
            raise MaintenanceError("The restore server must be at least as new as the backup source.")
        try:
            missing = [role for role in roles if not admin.execute(
                "SELECT 1 FROM pg_roles WHERE rolname=%s", [role]).fetchone()]
            if missing:
                other_databases = admin.execute("""SELECT 1 FROM pg_database
                    WHERE NOT datistemplate AND datname<>current_database() LIMIT 1""").fetchone()
                user_tables = admin.execute("SELECT 1 FROM pg_tables WHERE schemaname='public' LIMIT 1").fetchone()
                if other_databases or user_tables:
                    raise MaintenanceError("Missing policy roles require a fresh, isolated verification server.")
                for role in missing:
                    admin.execute(sql.SQL("""CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
                        NOREPLICATION NOBYPASSRLS""").format(sql.Identifier(role)))
                    created_roles.append(role)
                    admin.execute(sql.SQL("COMMENT ON ROLE {} IS {}").format(sql.Identifier(role), sql.Literal(marker)))
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
            created = True
            admin.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)))
            target = {**parameters, "dbname": name}
            with path.open("rb") as stream:
                pg_tool("pg_restore", target,
                        ["--exit-on-error", "--single-transaction", "--clean", "--if-exists",
                         "--no-owner", "--no-privileges", "--dbname=" + name],
                        major=metadata["server_major"], stdin=stream)
            with connect(target) as restored:
                start_readonly(restored)
                signature = database_signature(restored)
                if signature != metadata["signature"] or migration_state(restored) != metadata["applied_migrations"]:
                    raise MaintenanceError("Restored rows, relationships, policies or migration state differ from the backup snapshot.")
        finally:
            if created:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            for role in reversed(created_roles):
                row = admin.execute("SELECT shobj_description(oid,'pg_authid') FROM pg_roles WHERE rolname=%s", [role]).fetchone()
                if row and row[0] != marker:
                    raise MaintenanceError("Temporary verification role ownership changed; automatic cleanup stopped.")
                if row:
                    # No CASCADE or DROP OWNED: unrelated dependencies must stop cleanup.
                    admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
    proof = {"format": VERSION, "verified_utc": datetime.now(timezone.utc).isoformat(),
             "sha256": metadata["sha256"], "signature": signature, "isolated_database_removed": True,
             "temporary_roles_removed": len(created_roles)}
    write_private_json(proof_path(path), proof)
    return {"status": "restore_verified", "tables": signature["tables"], "rows": signature["rows"],
            "isolated_database_removed": True, "temporary_roles_removed": len(created_roles)}


def verify_in_owned_container(backup):
    path, metadata = read_backup(backup)
    if proof_path(path).exists():
        raise MaintenanceError("This backup already has a verification receipt; use a new backup for a new run.")
    docker, env, image = local_postgres_image(metadata["server_major"])
    nonce = secrets.token_hex(12)
    name = "petnote-verify-" + nonce
    password = secrets.token_urlsafe(40)
    env = {k: v for k, v in env.items() if not k.upper().startswith("PG")}
    env["POSTGRES_PASSWORD"] = password
    created = False
    attempted = False

    def command(*arguments):
        result = subprocess.run([docker, *arguments], env=env, capture_output=True, timeout=90)
        if result.returncode:
            raise MaintenanceError("The isolated PostgreSQL verification container could not be managed.")
        return result.stdout

    try:
        attempted = True
        command("run", "--detach", "--pull", "never", "--name", name,
                "--label", "petnote.verify=" + nonce, "--publish", "127.0.0.1::5432",
                "--env", "POSTGRES_PASSWORD", image)
        created = True
        info = json.loads(command("inspect", name))[0]
        if info["Config"]["Labels"].get("petnote.verify") != nonce:
            raise MaintenanceError("The verification container ownership check failed.")
        binding = info["NetworkSettings"]["Ports"]["5432/tcp"]
        if len(binding) != 1 or binding[0]["HostIp"] != "127.0.0.1":
            raise MaintenanceError("The verification database must be bound only to loopback.")
        target = {"host": "127.0.0.1", "port": str(int(binding[0]["HostPort"])), "dbname": "postgres",
                  "user": "postgres", "password": password, "sslmode": "disable", "connect_timeout": "2"}
        for attempt in range(30):
            try:
                with connect(target):
                    pass
                break
            except psycopg.Error:
                if attempt == 29:
                    raise MaintenanceError("The isolated verification database did not become ready.") from None
                time.sleep(1)
        result = verify_backup(path, target)
    finally:
        if attempted:
            inspected = subprocess.run([docker, "inspect", name], env=env, capture_output=True, timeout=30)
            if not inspected.returncode:
                info = json.loads(inspected.stdout)[0]
                if info["Config"]["Labels"].get("petnote.verify") != nonce:
                    raise MaintenanceError("The verification container ownership changed; automatic cleanup stopped.")
                command("rm", "--force", "--volumes", name)
            elif created:
                raise MaintenanceError("Could not confirm cleanup of the owned verification container.")
    return {**result, "isolated_container_removed": True}


def configure_runtime_role(cursor, role, password, tables, *, allow_existing=False):
    """Apply narrowly scoped grants in the caller's transaction; never commit."""
    if not re.fullmatch(r"petnote_runtime(?:_[a-z0-9]{1,16})?", role):
        raise MaintenanceError("Choose a dedicated PetNote runtime role name.")
    tables = sorted(set(tables))
    if not tables or any(not re.fullmatch(r"(?:care|auth|django)_[a-z0-9_]+", name) for name in tables):
        raise MaintenanceError("Runtime grants require the exact application table set.")
    cursor.execute("SELECT oid,current_database() FROM pg_database WHERE datname=current_database()")
    database_id, database_name = cursor.fetchone()
    marker = f"PetNote runtime role v1 database {database_id}"
    cursor.execute("SELECT oid,shobj_description(oid,'pg_authid') FROM pg_roles WHERE rolname=%s", [role])
    found = cursor.fetchone()
    if found:
        if not allow_existing or found[1] != marker:
            raise MaintenanceError("The requested runtime role already exists or belongs to another database.")
    else:
        if not isinstance(password, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", password):
            raise MaintenanceError("Supply a new random runtime password through its named environment variable.")
        verifier = cursor.connection.pgconn.encrypt_password(
            password.encode(), role.encode(), algorithm=b"scram-sha-256").decode()
        cursor.execute(sql.SQL("""CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS PASSWORD {}""").format(sql.Identifier(role), sql.Literal(verifier)))
        cursor.execute(sql.SQL("COMMENT ON ROLE {} IS {}").format(sql.Identifier(role), sql.Literal(marker)))
    cursor.execute("""SELECT oid,rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls,rolcanlogin
        FROM pg_roles WHERE rolname=%s""", [role])
    record = cursor.fetchone()
    if not record or any(record[1:6]) or not record[6]:
        raise MaintenanceError("The runtime role must have login and no administrative capabilities.")
    role_id = record[0]
    cursor.execute("""SELECT
        EXISTS(SELECT 1 FROM pg_auth_members WHERE member=%s),
        EXISTS(SELECT 1 FROM pg_class WHERE relowner=%s),
        EXISTS(SELECT 1 FROM pg_namespace WHERE nspowner=%s),
        EXISTS(SELECT 1 FROM pg_database WHERE datdba=%s),
        has_schema_privilege(%s,'public','CREATE'),
        has_database_privilege(%s,current_database(),'CREATE')""", [role_id] * 6)
    if any(cursor.fetchone()):
        raise MaintenanceError("Inherited privileges, ownership or schema creation prevent a restricted runtime role.")
    cursor.execute("""SELECT c.relname,c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND c.relname=ANY(%s)""", [tables])
    actual = dict(cursor.fetchall())
    if set(actual) != set(tables):
        raise MaintenanceError("All application tables must exist before runtime grants are configured.")
    cursor.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
        sql.Identifier(database_name), sql.Identifier(role)))
    cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
    policy = "petnote_runtime_" + hashlib.sha256(role.encode()).hexdigest()[:16]
    for table, oid in sorted(actual.items()):
        cursor.execute("""SELECT EXISTS(SELECT 1 FROM pg_policy WHERE polrelid=%s AND NOT polpermissive
            AND (0=ANY(polroles) OR %s=ANY(polroles)))""", [oid, role_id])
        if cursor.fetchone()[0]:
            raise MaintenanceError("A restrictive policy requires an explicit review before runtime access is configured.")
        cursor.execute("""SELECT polpermissive,polcmd,polroles,pg_get_expr(polqual,polrelid),
            pg_get_expr(polwithcheck,polrelid) FROM pg_policy WHERE polrelid=%s AND polname=%s""", [oid, policy])
        existing = cursor.fetchone()
        if existing and not (existing[0] and existing[1] == "*" and list(existing[2]) == [role_id]
                             and all(str(value).strip("() ") == "true" for value in existing[3:])):
            raise MaintenanceError("An existing runtime policy does not match the managed policy.")
        cursor.execute(sql.SQL("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(table)))
        cursor.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE,DELETE ON public.{} TO {}").format(
            sql.Identifier(table), sql.Identifier(role)))
        if not existing:
            cursor.execute(sql.SQL("CREATE POLICY {} ON public.{} FOR ALL TO {} USING (true) WITH CHECK (true)").format(
                sql.Identifier(policy), sql.Identifier(table), sql.Identifier(role)))
    cursor.execute("""SELECT DISTINCT sequence.relname FROM pg_class sequence
        JOIN pg_namespace n ON n.oid=sequence.relnamespace JOIN pg_depend d ON d.objid=sequence.oid
        WHERE n.nspname='public' AND sequence.relkind='S' AND d.refobjid=ANY(%s)
          AND d.deptype IN ('a','i') ORDER BY sequence.relname""", [list(actual.values())])
    sequences = [row[0] for row in cursor.fetchall()]
    for sequence in sequences:
        cursor.execute(sql.SQL("GRANT USAGE,SELECT ON SEQUENCE public.{} TO {}").format(
            sql.Identifier(sequence), sql.Identifier(role)))
    return {"status": "configured", "tables": len(tables), "sequences": len(sequences),
            "administrative_capabilities": False}


def refresh_runtime_roles(cursor, tables):
    cursor.execute("""SELECT rolname FROM pg_roles WHERE shobj_description(oid,'pg_authid') =
        'PetNote runtime role v1 database ' ||
        (SELECT oid::text FROM pg_database WHERE datname=current_database()) ORDER BY rolname""")
    roles = [row[0] for row in cursor.fetchall()]
    for role in roles:
        configure_runtime_role(cursor, role, None, tables, allow_existing=True)
    return len(roles)


def configure_django(parameters):
    sys.path.insert(0, str(ROOT))
    from django.conf import settings
    if settings.configured:
        raise MaintenanceError("Run database maintenance in its own process.")
    settings.configure(
        SECRET_KEY=secrets.token_urlsafe(64), DEBUG=False, USE_TZ=True, TIME_ZONE="Asia/Seoul",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
                        "django.contrib.messages", "django.contrib.staticfiles", "care.apps.CareConfig"],
        DATABASES={"default": {"ENGINE": "django.db.backends.postgresql", "HOST": parameters["host"],
                              "PORT": parameters["port"], "NAME": parameters["dbname"],
                              "USER": parameters["user"], "PASSWORD": parameters.get("password", ""),
                              "CONN_MAX_AGE": 0, "OPTIONS": {"sslmode": parameters["sslmode"],
                                                            "connect_timeout": 10, "prepare_threshold": None}}},
    )
    import django
    django.setup()


def lock_backup_state(cursor, metadata):
    """Block application writes and recheck the snapshot within the mutation."""
    cursor.execute("SET LOCAL lock_timeout = '10s'")
    cursor.execute("SET LOCAL statement_timeout = '120s'")
    cursor.execute("SET LOCAL TIME ZONE 'UTC'")
    cursor.execute("SET LOCAL row_security = off")
    cursor.execute("""SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND NOT c.relispartition ORDER BY c.relname""")
    tables = [row[0] for row in cursor.fetchall()]
    if tables:
        cursor.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(
            sql.SQL(",").join(sql.Identifier("public", table) for table in tables)))
    if (migration_state(cursor.connection) != metadata["applied_migrations"]
            or database_signature(cursor.connection) != metadata["signature"]):
        raise MaintenanceError("The database changed after this backup; create and verify a new backup.")


def validate_maintenance_backup(parameters, backup, confirmed):
    if not confirmed:
        raise MaintenanceError("Migration requires --confirm-maintenance after pausing application writes and the scheduled worker.")
    path, metadata = read_backup(backup)
    try:
        proof = json.loads(proof_path(path).read_text(encoding="utf8"))
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(metadata["created_utc"])).total_seconds()
        if (not 0 <= age <= 86400 or metadata["source_identity"] != identity(parameters)
                or proof["sha256"] != metadata["sha256"] or proof["signature"] != metadata["signature"]
                or not proof["isolated_database_removed"]):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        raise MaintenanceError("Migration requires a matching backup from the last 24 hours and successful isolated restore verification.") from None
    with connect(parameters) as inspection:
        start_readonly(inspection)
        if (migration_state(inspection) != metadata["applied_migrations"]
                or database_signature(inspection) != metadata["signature"]):
            raise MaintenanceError("The database changed after this backup; pause writes, then create and verify a new backup.")
    return metadata


@clean_pg_environment()
def migrate_database(parameters, backup, confirmed):
    metadata = validate_maintenance_backup(parameters, backup, confirmed)
    configure_django(parameters)
    from django.core.management import call_command
    from django.db import connection, transaction
    from django.db.migrations.executor import MigrationExecutor
    from care.management.commands.check_data_api_protection import application_tables, inspect_protection

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_xact_lock(721449619013)")
                if not cursor.fetchone()[0]:
                    raise MaintenanceError("Another database migration is already running.")
                lock_backup_state(cursor, metadata)
                cursor.execute("SET LOCAL lock_timeout = '10s'")
                cursor.execute("SET LOCAL statement_timeout = '120s'")
                cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
                before = {row[0] for row in cursor.fetchall()}
                current = []
                if "django_migrations" in before:
                    cursor.execute("SELECT app,name FROM public.django_migrations ORDER BY app,name")
                    current = [list(row) for row in cursor.fetchall()]
                if current != metadata["applied_migrations"]:
                    raise MaintenanceError("The migration state changed; create and verify a new backup.")
            executor = MigrationExecutor(connection)
            plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
            if any(backward or not migration.atomic for migration, backward in plan):
                raise MaintenanceError("This maintenance command only supports atomic forward migrations.")
            call_command("migrate", interactive=False, verbosity=0, stdout=io.StringIO(), stderr=io.StringIO())
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
                cursor.execute("SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated')")
                roles = [row[0] for row in cursor.fetchall()]
                if roles:
                    for table in set(application_tables()) - before:
                        cursor.execute(sql.SQL("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(table)))
                        for role in roles:
                            cursor.execute(sql.SQL("REVOKE ALL ON public.{} FROM {}").format(
                                sql.Identifier(table), sql.Identifier(role)))
                refresh_runtime_roles(cursor, application_tables())
            protection = inspect_protection(connection)
            if protection.status not in {"protected", "skip_roles"}:
                raise MaintenanceError("Data API protection failed; all changes in this migration were rolled back.")
            call_command("seed_references", verbosity=0, stdout=io.StringIO(), stderr=io.StringIO())
    finally:
        connection.close()
    return {"status": "migrated", "applied": len(plan), "data_api": protection.status}


@clean_pg_environment()
def configure_runtime_database(parameters, backup, confirmed, role, password_env):
    metadata = validate_maintenance_backup(parameters, backup, confirmed)
    if not ENV_NAME.fullmatch(password_env):
        raise MaintenanceError("Use a named environment variable for the new runtime password.")
    password = os.environ.get(password_env, "")
    configure_django(parameters)
    from django.db import connection, transaction
    from care.management.commands.check_data_api_protection import application_tables, inspect_protection
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_xact_lock(721449619013)")
                if not cursor.fetchone()[0]:
                    raise MaintenanceError("Another database maintenance operation is running.")
                lock_backup_state(cursor, metadata)
                cursor.execute("SET LOCAL lock_timeout = '10s'")
                cursor.execute("SET LOCAL statement_timeout = '120s'")
                cursor.execute("SELECT app,name FROM public.django_migrations ORDER BY app,name")
                if [list(row) for row in cursor.fetchall()] != metadata["applied_migrations"]:
                    raise MaintenanceError("The migration state changed; create and verify a new backup.")
                result = configure_runtime_role(cursor, role, password, application_tables())
            if inspect_protection(connection).status not in {"protected", "skip_roles"}:
                raise MaintenanceError("Data API protection failed; runtime role changes were rolled back.")
    finally:
        connection.close()
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection-env", default=MAINTENANCE_ENV)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("inspect")
    command = commands.add_parser("plan-data-api-grants")
    command.add_argument("--output", required=True)
    command.add_argument("--executor-role", help="Expected table owner when applying or undoing the plan.")
    command = commands.add_parser("backup")
    command.add_argument("--output", required=True)
    command = commands.add_parser("verify-backup")
    command.add_argument("--backup", required=True)
    command = commands.add_parser("migrate")
    command.add_argument("--backup", required=True)
    command.add_argument("--confirm-maintenance", action="store_true")
    command = commands.add_parser("configure-runtime-role")
    command.add_argument("--backup", required=True)
    command.add_argument("--confirm-maintenance", action="store_true")
    command.add_argument("--role", default="petnote_runtime")
    command.add_argument("--password-env", default="PETNOTE_RUNTIME_PASSWORD")
    args = parser.parse_args(argv)
    try:
        if args.command == "verify-backup":
            result = verify_in_owned_container(args.backup)
        else:
            parameters = connection_parameters(args.connection_env)
            if args.command == "inspect":
                result = inspect_database(parameters)
            elif args.command == "plan-data-api-grants":
                result = plan_data_api_grants(parameters, args.output, args.executor_role)
            elif args.command == "backup":
                result = backup_database(parameters, args.output)
            elif args.command == "migrate":
                result = migrate_database(parameters, args.backup, args.confirm_maintenance)
            else:
                result = configure_runtime_database(parameters, args.backup, args.confirm_maintenance,
                                                    args.role, args.password_env)
    except MaintenanceError as error:
        parser.exit(1, str(error) + "\n")
    except Exception:
        parser.exit(1, "Database maintenance failed. No credentials or raw database diagnostics were logged.\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
