"""Read-only guard for the application database login role."""
from dataclasses import dataclass

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections, transaction


ROLE_SQL = """
    SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls,
           EXISTS (
               SELECT 1 FROM pg_auth_members membership
               WHERE membership.member = pg_roles.oid
           ),
           EXISTS (SELECT 1 FROM pg_class WHERE relowner=pg_roles.oid)
             OR EXISTS (SELECT 1 FROM pg_namespace WHERE nspowner=pg_roles.oid)
             OR EXISTS (SELECT 1 FROM pg_database WHERE datdba=pg_roles.oid),
           has_schema_privilege(oid,'public','CREATE'),
           has_database_privilege(oid,current_database(),'CREATE')
    FROM pg_roles WHERE rolname=current_user
"""


@dataclass(frozen=True)
class RuntimeRoleResult:
    status: str


def inspect_runtime_role(database):
    if database.vendor != "postgresql":
        return RuntimeRoleResult("skip_backend")
    nested = database.in_atomic_block
    with transaction.atomic(using=database.alias):
        with database.cursor() as cursor:
            if not nested:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cursor.execute(ROLE_SQL)
            row = cursor.fetchone()
            if row is None or len(row) != 9:
                return RuntimeRoleResult("unverified")
            return RuntimeRoleResult("privileged" if any(row) else "restricted")


class Command(BaseCommand):
    help = "Check that the PostgreSQL runtime login has no administrative role capabilities."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)

    def handle(self, *args, **options):
        try:
            result = inspect_runtime_role(connections[options["database"]])
        except Exception:
            raise CommandError("Runtime database role could not be verified.") from None
        if result.status == "skip_backend":
            self.stdout.write("Runtime database role check skipped: PostgreSQL is not in use.")
        elif result.status == "restricted":
            self.stdout.write("Runtime database role has no administrative capabilities.")
        elif result.status == "privileged":
            raise CommandError("Runtime database role has administrative capabilities; configure a dedicated application role.") from None
        else:
            raise CommandError("Runtime database role could not be verified.") from None
