"""Read-only guard against exposing Django tables through PostgreSQL API roles."""
from dataclasses import dataclass

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.migrations.recorder import MigrationRecorder


APP_LABELS = frozenset({"auth", "contenttypes", "sessions", "care"})
API_ROLES = ("anon", "authenticated")

ROLE_SQL = """
    SELECT oid, rolname, rolsuper, rolbypassrls
    FROM pg_catalog.pg_roles WHERE rolname = ANY(%s) ORDER BY rolname
"""

# Query only metadata and booleans. In particular, never fetch policy names,
# expressions, credentials, or application rows. PostgreSQL's privilege inquiry
# functions account for PUBLIC grants, inherited roles, and column-level grants.
ACCESS_SQL = """
    SELECT c.relname, r.rolname, c.relkind, c.relrowsecurity,
           pg_catalog.pg_has_role(r.oid, c.relowner, 'USAGE') AS owns_table,
           pg_catalog.has_any_column_privilege(r.oid, c.oid, 'SELECT'),
           pg_catalog.has_any_column_privilege(r.oid, c.oid, 'INSERT'),
           pg_catalog.has_any_column_privilege(r.oid, c.oid, 'UPDATE'),
           pg_catalog.has_table_privilege(r.oid, c.oid, 'DELETE'),
           EXISTS (
               SELECT 1 FROM pg_catalog.pg_policy p
               WHERE p.polrelid = c.oid AND EXISTS (
                   SELECT 1 FROM unnest(p.polroles) AS granted(role_oid)
                   WHERE CASE WHEN granted.role_oid = 0 THEN true
                         ELSE pg_catalog.pg_has_role(r.oid, granted.role_oid, 'USAGE') END
               )
           ) AS applicable_policy,
           pg_catalog.has_table_privilege(r.oid, c.oid, 'TRUNCATE,TRIGGER') OR
           pg_catalog.has_any_column_privilege(r.oid, c.oid, 'REFERENCES') AS can_manage_table
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN pg_catalog.pg_roles r
    WHERE n.nspname = 'public' AND c.relname = ANY(%s) AND r.rolname = ANY(%s)
    ORDER BY c.relname, r.rolname
"""


def application_tables():
    """Exact model and automatic M2M tables, never a public-schema prefix scan."""
    names = {
        model._meta.db_table
        for model in apps.get_models(include_auto_created=True)
        if model._meta.app_label in APP_LABELS
        and model._meta.managed and not model._meta.proxy and not model._meta.swapped
    }
    names.add(MigrationRecorder.Migration._meta.db_table)
    return sorted(names)


@dataclass(frozen=True)
class ProtectionResult:
    status: str
    table_count: int = 0
    role_count: int = 0


def inspect_protection(database):
    if database.vendor != "postgresql":
        return ProtectionResult("skip_backend")

    nested = database.in_atomic_block
    with transaction.atomic(using=database.alias):
        with database.cursor() as cursor:
            if not nested:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            # A caller-owned transaction is left unchanged; every inspection
            # query still consists exclusively of SELECTs against pg_catalog.
            cursor.execute(ROLE_SQL, [list(API_ROLES)])
            roles = cursor.fetchall()
            if not roles:
                return ProtectionResult("skip_roles")
            if any(superuser or bypass for _, _, superuser, bypass in roles):
                return ProtectionResult("unsafe_role", role_count=len(roles))

            names = application_tables()
            role_names = {name for _, name, _, _ in roles}
            cursor.execute(ACCESS_SQL, [names, list(API_ROLES)])
            access = cursor.fetchall()
            expected = {(table, role) for table in names for role in role_names}
            actual = {(row[0], row[1]) for row in access}
            if actual != expected or len(access) != len(expected) or any(row[2] not in {"r", "p"} for row in access):
                return ProtectionResult("unverified_tables", len(names), len(roles))

            for _, _, _, rls, owner, select, insert, update, delete, policy, management in access:
                # API roles must not own these tables, even with FORCE RLS:
                # owners can change their policies or disable row security.
                if owner:
                    return ProtectionResult("unsafe_owner", len(names), len(roles))
                if management:
                    return ProtectionResult("unsafe_table_management", len(names), len(roles))
                # Default-deny RLS is safe without an applicable policy. Policy
                # presence is deliberately conservative: do not try to prove an
                # arbitrary policy expression (including restrictive policies)
                # permanently denies access.
                if any((select, insert, update, delete)) and (not rls or policy):
                    return ProtectionResult("exposed_tables", len(names), len(roles))
    return ProtectionResult("protected", len(names), len(roles))


class Command(BaseCommand):
    help = "Check that PostgreSQL Data API roles cannot access Django application tables."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)

    def handle(self, *args, **options):
        try:
            result = inspect_protection(connections[options["database"]])
        except Exception:
            # PostgreSQL/libpq errors may include connection details or SQL.
            raise CommandError("Data API protection could not be verified.") from None

        errors = {
            "unsafe_role": "Data API protection failed: an API role can bypass row security.",
            "unsafe_owner": "Data API protection failed: an API role owns Django application tables.",
            "unsafe_table_management": "Data API protection failed: an API role has table-management privileges.",
            "exposed_tables": "Data API protection failed: API privileges can expose Django application tables.",
            "unverified_tables": "Data API protection could not verify all Django application tables.",
        }
        if result.status in errors:
            raise CommandError(errors[result.status]) from None
        if result.status == "skip_backend":
            self.stdout.write("Data API protection check skipped: PostgreSQL is not in use.")
        elif result.status == "skip_roles":
            self.stdout.write("Data API protection check skipped: anon/authenticated roles are absent.")
        elif result.status == "protected":
            self.stdout.write(
                f"Data API protection verified for {result.table_count} Django tables and {result.role_count} API roles."
            )
        else:
            raise CommandError("Data API protection could not be verified.") from None
