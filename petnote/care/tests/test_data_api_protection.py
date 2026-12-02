"""Data API privacy decisions, safe diagnostics, and real PostgreSQL ACL/RLS checks."""
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace
from unittest import SkipTest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.test import SimpleTestCase, TestCase

from care.management.commands import check_data_api_protection as guard


class DataApiProtectionTests(SimpleTestCase):
    roles = [(11, "anon", False, False), (12, "authenticated", False, False)]

    def inspect(self, *, roles=None, rls=True, owner=False, grants=None, policy=False,
                management=False, vendor="postgresql", nested=False, rows=None):
        if roles is None:
            roles = self.roles
        if grants is None:
            grants = [True, True, True, True]
        if rows is None:
            rows = [("care_room", role[1], "r", rls, owner, *grants, policy, management) for role in roles]
        cursor = MagicMock()
        cursor.fetchall.side_effect = [roles, rows]
        database = SimpleNamespace(vendor=vendor, alias="default", in_atomic_block=nested,
                                   cursor=MagicMock())
        database.cursor.return_value.__enter__.return_value = cursor
        with patch.object(guard.transaction, "atomic", return_value=nullcontext()), \
             patch.object(guard, "application_tables", return_value=["care_room"]):
            result = guard.inspect_protection(database)
        return result, database, cursor

    def test_scope_is_exact_model_tables_with_auth_through_tables_and_recorder(self):
        tables = set(guard.application_tables())
        self.assertTrue({"auth_user", "auth_group", "auth_permission", "auth_user_groups",
                         "auth_user_user_permissions", "auth_group_permissions",
                         "django_content_type", "django_session", "django_migrations",
                         "care_room", "care_automaticrecordrule"} <= tables)
        self.assertNotIn("care_unrelated_extension", tables)
        self.assertNotIn("auth_users", tables)

        def model(label, table, **flags):
            return SimpleNamespace(_meta=SimpleNamespace(
                app_label=label, db_table=table, managed=flags.get("managed", True),
                proxy=flags.get("proxy", False), swapped=flags.get("swapped", False)))

        models = [model("care", "care_kept"), model("other", "care_looks_owned"),
                  model("care", "care_unmanaged", managed=False),
                  model("care", "care_proxy", proxy=True), model("care", "care_swapped", swapped=True)]
        with patch.object(guard.apps, "get_models", return_value=models) as get_models:
            self.assertEqual(guard.application_tables(), ["care_kept", "django_migrations"])
        get_models.assert_called_once_with(include_auto_created=True)

    def test_sqlite_skips_without_querying(self):
        result, database, _ = self.inspect(vendor="sqlite")
        self.assertEqual(result.status, "skip_backend")
        database.cursor.assert_not_called()

    def test_plain_postgresql_without_api_roles_skips(self):
        result, _, cursor = self.inspect(roles=[])
        self.assertEqual(result.status, "skip_roles")
        self.assertEqual(len(cursor.execute.call_args_list), 2)
        self.assertNotIn("pg_policy", cursor.execute.call_args_list[-1].args[0])

    def test_each_data_privilege_needs_rls_and_no_applicable_policy(self):
        for index, privilege in enumerate(("SELECT", "INSERT", "UPDATE", "DELETE")):
            grants = [position == index for position in range(4)]
            for rls, policy, expected in ((False, False, "exposed_tables"),
                                          (False, True, "exposed_tables"),
                                          (True, False, "protected"),
                                          (True, True, "exposed_tables")):
                with self.subTest(privilege=privilege, rls=rls, policy=policy):
                    result, _, _ = self.inspect(rls=rls, policy=policy, grants=grants)
                    self.assertEqual(result.status, expected)

    def test_policy_without_data_privileges_is_not_data_access(self):
        result, _, _ = self.inspect(rls=True, policy=True, grants=[False] * 4)
        self.assertEqual(result.status, "protected")

    def test_superuser_and_bypassrls_api_roles_are_rejected(self):
        for superuser, bypass in ((True, False), (False, True)):
            with self.subTest(superuser=superuser, bypass=bypass):
                result, _, cursor = self.inspect(roles=[(11, "anon", superuser, bypass)])
                self.assertEqual(result.status, "unsafe_role")
                self.assertNotIn("pg_policy", cursor.execute.call_args_list[-1].args[0])

    def test_owner_is_rejected_even_with_rls_and_revoked_data_grants(self):
        result, _, _ = self.inspect(rls=True, owner=True, grants=[False] * 4)
        self.assertEqual(result.status, "unsafe_owner")

    def test_table_management_is_rejected_regardless_of_row_security(self):
        for rls in (True, False):
            with self.subTest(rls=rls):
                result, _, _ = self.inspect(rls=rls, grants=[False] * 4, management=True)
                self.assertEqual(result.status, "unsafe_table_management")

    def test_missing_or_wrong_kind_of_application_table_fails_closed(self):
        for rows in ([], [("care_room", "anon", "v", True, False, True, True, True, True, False)],
                     [("care_unrelated", "anon", "r", True, False, False, False, False, False, False)]):
            with self.subTest(rows=rows):
                result, _, _ = self.inspect(roles=self.roles[:1], rows=rows)
                self.assertEqual(result.status, "unverified_tables")

    def test_queries_are_read_only_and_never_select_policy_text(self):
        result, _, cursor = self.inspect()
        self.assertEqual(result.status, "protected")
        statements = cursor.execute.call_args_list
        self.assertEqual(statements[0].args[0],
                         "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        self.assertTrue(all(item.args[0].lstrip().startswith("SELECT") for item in statements[1:]))
        self.assertEqual(statements[-1].args[1], [["care_room"], ["anon", "authenticated"]])
        for private_column in ("polqual", "polwithcheck", "polname", "pg_get_expr"):
            self.assertNotIn(private_column, guard.ACCESS_SQL)
        self.assertNotIn(" LIKE ", guard.ACCESS_SQL.upper())

    def test_command_does_not_change_a_caller_owned_transaction(self):
        _, _, cursor = self.inspect(nested=True)
        self.assertTrue(all(item.args[0].lstrip().startswith("SELECT")
                            for item in cursor.execute.call_args_list))

    def test_command_reports_safe_skips_and_success(self):
        for status in ("skip_backend", "skip_roles", "protected"):
            with self.subTest(status=status), patch.object(
                    guard, "inspect_protection", return_value=guard.ProtectionResult(status, 30, 2)):
                output = StringIO()
                call_command("check_data_api_protection", stdout=output)
                self.assertIn("skipped" if status.startswith("skip") else "verified", output.getvalue())

    def test_command_errors_hide_database_and_policy_details(self):
        private = "postgresql://private-user:private-password@private-host/db policy-private-text"
        output, errors = StringIO(), StringIO()
        with patch.object(guard, "inspect_protection", side_effect=OperationalError(private)):
            with self.assertRaises(CommandError) as caught:
                call_command("check_data_api_protection", stdout=output, stderr=errors)
        self.assertEqual(str(caught.exception), "Data API protection could not be verified.")
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertEqual(output.getvalue() + errors.getvalue(), "")
        self.assertNotIn(private, str(caught.exception))

    def test_each_unsafe_result_stops_the_management_command(self):
        for status in ("unsafe_role", "unsafe_owner", "unsafe_table_management", "exposed_tables", "unverified_tables"):
            with self.subTest(status=status), patch.object(
                    guard, "inspect_protection", return_value=guard.ProtectionResult(status, 1, 1)):
                with self.assertRaises(CommandError):
                    call_command("check_data_api_protection", stdout=StringIO())


class DataApiProtectionPostgreSQLTests(TestCase):
    """Temporary roles/tables live entirely inside TestCase's rolled-back transaction."""

    @classmethod
    def setUpClass(cls):
        if connection.vendor != "postgresql":
            raise SkipTest("PostgreSQL ACL/RLS integration requires PostgreSQL.")
        name = str(connection.settings_dict["NAME"])
        if not (name.startswith("test_") or name == "petnote_operations_api_guard_test"):
            raise SkipTest("Role fixtures require an isolated test database.")
        super().setUpClass()

    @classmethod
    def setUpTestData(cls):
        from psycopg import sql
        with connection.cursor() as cursor:
            cursor.execute("SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user")
            if not cursor.fetchone()[0]:
                raise SkipTest("Transactional role fixtures require a PostgreSQL superuser test role.")
            suffix = uuid4().hex[:12]
            cls.api_roles = ("petnote_guard_anon_" + suffix, "petnote_guard_auth_" + suffix)
            cls.group_role = "petnote_guard_group_" + suffix
            cls.table = "care_guard_fixture_" + suffix
            cls.unrelated = "care_guard_unrelated_" + suffix
            cls.other_schema = "petnote_guard_" + suffix
            for role in (*cls.api_roles, cls.group_role):
                cursor.execute(sql.SQL("CREATE ROLE {} NOLOGIN INHERIT NOSUPERUSER NOBYPASSRLS").format(sql.Identifier(role)))
            for table in (cls.table, cls.unrelated):
                cursor.execute(sql.SQL("CREATE TABLE public.{} (id bigint PRIMARY KEY, note text)").format(sql.Identifier(table)))
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.other_schema)))
            cursor.execute(sql.SQL("CREATE TABLE {}.{} (id bigint PRIMARY KEY, note text)").format(
                sql.Identifier(cls.other_schema), sql.Identifier(cls.table)))

    def setUp(self):
        role_patch = patch.object(guard, "API_ROLES", self.api_roles)
        table_patch = patch.object(guard, "application_tables", return_value=[self.table])
        role_patch.start()
        table_patch.start()
        self.addCleanup(role_patch.stop)
        self.addCleanup(table_patch.stop)

    def execute(self, statement, *identifiers):
        from psycopg import sql
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL(statement).format(*(sql.Identifier(value) for value in identifiers)))

    def check(self, *, fail=False):
        output = StringIO()
        if fail:
            with self.assertRaises(CommandError):
                call_command("check_data_api_protection", stdout=output)
            self.assertEqual(output.getvalue(), "")
        else:
            call_command("check_data_api_protection", stdout=output)
            self.assertIn("verified for 1 Django tables and 2 API roles", output.getvalue())

    def test_effective_table_grants_fail_without_rls_for_every_data_operation(self):
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            with self.subTest(privilege=privilege):
                self.execute(f"GRANT {privilege} ON public.{{}} TO {{}}", self.table, self.api_roles[0])
                self.check(fail=True)
                self.execute(f"REVOKE {privilege} ON public.{{}} FROM {{}}", self.table, self.api_roles[0])

    def test_column_grants_cannot_bypass_detection(self):
        for privilege in ("SELECT", "INSERT", "UPDATE"):
            with self.subTest(privilege=privilege):
                self.execute(f"GRANT {privilege} (note) ON public.{{}} TO {{}}", self.table, self.api_roles[0])
                self.check(fail=True)
                self.execute(f"REVOKE {privilege} (note) ON public.{{}} FROM {{}}", self.table, self.api_roles[0])

    def test_default_deny_rls_blocks_granted_api_roles(self):
        self.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.{} TO {}", self.table, self.api_roles[0])
        self.execute("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY", self.table)
        self.check()

    def test_management_grants_fail_even_with_default_deny_rls(self):
        self.execute("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY", self.table)
        self.execute("GRANT {} TO {}", self.group_role, self.api_roles[0])
        for privilege in ("TRUNCATE", "TRIGGER", "REFERENCES", "REFERENCES (note)"):
            with self.subTest(privilege=privilege):
                self.execute(f"GRANT {privilege} ON public.{{}} TO {{}}", self.table, self.group_role)
                self.check(fail=True)
                self.execute(f"REVOKE {privilege} ON public.{{}} FROM {{}}", self.table, self.group_role)
                self.check()

    def test_public_and_inherited_privileges_are_detected(self):
        self.execute("GRANT SELECT ON public.{} TO PUBLIC", self.table)
        self.check(fail=True)
        self.execute("REVOKE SELECT ON public.{} FROM PUBLIC", self.table)
        self.execute("GRANT SELECT ON public.{} TO {}", self.table, self.group_role)
        self.execute("GRANT {} TO {}", self.group_role, self.api_roles[0])
        self.check(fail=True)

    def test_direct_public_and_inherited_policies_are_conservatively_rejected(self):
        self.execute("GRANT SELECT ON public.{} TO {}", self.table, self.api_roles[0])
        self.execute("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY", self.table)
        self.execute("GRANT {} TO {}", self.group_role, self.api_roles[0])
        for role in (self.api_roles[0], "PUBLIC", self.group_role):
            with self.subTest(role=role):
                # Even a currently false policy is not treated as proof that
                # arbitrary policy expressions will always deny future access.
                if role == "PUBLIC":
                    self.execute("CREATE POLICY guard_policy ON public.{} TO PUBLIC USING (false)", self.table)
                else:
                    self.execute("CREATE POLICY guard_policy ON public.{} TO {} USING (false)", self.table, role)
                self.check(fail=True)
                self.execute("DROP POLICY guard_policy ON public.{}", self.table)

    def test_policy_for_an_unrelated_role_does_not_apply(self):
        self.execute("GRANT SELECT ON public.{} TO {}", self.table, self.api_roles[0])
        self.execute("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY", self.table)
        self.execute("CREATE POLICY guard_policy ON public.{} TO {} USING (true)", self.table, self.group_role)
        self.check()

    def test_policy_without_grants_is_safe(self):
        self.execute("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY", self.table)
        self.execute("CREATE POLICY guard_policy ON public.{} TO PUBLIC USING (note = 'policy-private-marker')", self.table)
        self.check()

    def test_superuser_and_bypassrls_attributes_are_rejected(self):
        self.execute("ALTER ROLE {} BYPASSRLS", self.api_roles[0])
        self.check(fail=True)
        self.execute("ALTER ROLE {} NOBYPASSRLS SUPERUSER", self.api_roles[0])
        self.check(fail=True)

    def test_api_ownership_is_rejected_even_with_force_rls(self):
        self.execute("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY", self.table)
        self.execute("ALTER TABLE public.{} FORCE ROW LEVEL SECURITY", self.table)
        self.execute("ALTER TABLE public.{} OWNER TO {}", self.table, self.api_roles[0])
        self.check(fail=True)

    def test_inherited_ownership_is_detected(self):
        self.execute("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY", self.table)
        self.execute("ALTER TABLE public.{} OWNER TO {}", self.table, self.group_role)
        self.execute("GRANT {} TO {}", self.group_role, self.api_roles[0])
        self.check(fail=True)

    def test_unrelated_prefixed_table_and_other_schema_are_excluded(self):
        self.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.{} TO PUBLIC", self.unrelated)
        self.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON {}.{} TO PUBLIC", self.other_schema, self.table)
        self.check()
