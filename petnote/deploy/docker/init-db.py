"""Provision a separate PostgreSQL application role before schema migrations.

The configured administrator remains unchanged for existing-volume upgrades.
Only tables described by this application's models and migration ledger move.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


class BootstrapError(ValueError):
    """A setup error whose message does not include credentials."""


def secret(name):
    value, filename = os.environ.get(name), os.environ.get(name + "_FILE")
    if bool(value) == bool(filename):
        raise BootstrapError("Supply exactly one value or file for each database credential.")
    if filename:
        value = Path(filename).read_text(encoding="utf-8").strip()
    if not value:
        raise BootstrapError("Database credentials must not be empty.")
    return value


def configuration():
    values = {
        "host": os.environ.get("POSTGRES_HOST", "db"),
        "dbname": os.environ.get("POSTGRES_DB", "petnote"),
        "user": os.environ.get("POSTGRES_USER", "petnote"),
        "app_user": os.environ.get("POSTGRES_APP_USER", "petnote_app"),
    }
    for key in ("dbname", "user", "app_user"):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", values[key]):
            raise BootstrapError("Database and role names must be simple PostgreSQL identifiers.")
    if values["user"] == values["app_user"]:
        raise BootstrapError("Administrator and application roles must be different.")
    values["password"] = secret("POSTGRES_PASSWORD")
    values["app_password"] = secret("POSTGRES_APP_PASSWORD")
    if values["password"] == values["app_password"]:
        raise BootstrapError("Administrator and application credentials must be different.")
    return values


def application_tables():
    import django
    from django.apps import apps
    from django.conf import settings

    if not settings.configured:
        settings.configure(INSTALLED_APPS=[
            "django.contrib.auth", "django.contrib.contenttypes",
            "django.contrib.sessions", "care.apps.CareConfig",
        ])
    django.setup()
    return sorted({model._meta.db_table for model in apps.get_models(include_auto_created=True)}
                  | {"django_migrations"})


def initialize(values):
    tables = application_tables()
    connection = {key: values[key] for key in ("host", "dbname", "user", "password")}
    with psycopg.connect(**connection, connect_timeout=10) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(744079, 1)")
            cursor.execute(
                "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
                "FROM pg_roles WHERE rolname = %s", (values["app_user"],),
            )
            role = cursor.fetchone()
            if role and any(role):
                raise BootstrapError("The existing application role has elevated privileges.")
            cursor.execute(
                "SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
                "WHERE r.rolname = %s LIMIT 1", (values["app_user"],),
            )
            if cursor.fetchone():
                raise BootstrapError("The application role must not inherit or assume other roles.")
            if not role:
                cursor.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(values["app_user"])))
            encrypted = conn.pgconn.encrypt_password(
                values["app_password"].encode(), values["app_user"].encode(), b"scram-sha-256",
            ).decode()
            cursor.execute(sql.SQL(
                "ALTER ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
            ).format(sql.Identifier(values["app_user"]), sql.Literal(encrypted)))
            cursor.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(values["dbname"]), sql.Identifier(values["app_user"]),
            ))
            cursor.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(
                sql.Identifier(values["app_user"]),
            ))
            cursor.execute(
                "SELECT c.relname, r.rolname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_roles r ON r.oid = c.relowner "
                "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
                "AND c.relname = ANY(%s) ORDER BY c.relname", (tables,),
            )
            existing = cursor.fetchall()
            if any(owner not in (values["user"], values["app_user"]) for _, owner in existing):
                raise BootstrapError("An application table has an unexpected owner.")
            for table, owner in existing:
                if owner != values["app_user"]:
                    cursor.execute(sql.SQL("ALTER TABLE {}.{} OWNER TO {}").format(
                        sql.Identifier("public"), sql.Identifier(table),
                        sql.Identifier(values["app_user"]),
                    ))
    # Verify the actual login after committing the atomic role/schema changes.
    with psycopg.connect(
        host=values["host"], dbname=values["dbname"], user=values["app_user"],
        password=values["app_password"], connect_timeout=10,
    ) as conn:
        conn.execute("SELECT 1").fetchone()


def main():
    try:
        initialize(configuration())
    except BootstrapError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, psycopg.Error):
        print("Database role initialization failed; check database readiness and credentials.", file=sys.stderr)
        return 1
    print("Application database role is ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
