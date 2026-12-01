"""Runtime privilege checks fail closed without exposing connection details."""
import io
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from care.management.commands import check_runtime_database_role as guard


class RuntimeDatabaseRoleTests(SimpleTestCase):
    def database(self, flags, *, nested=False):
        database = MagicMock()
        database.vendor = "postgresql"
        database.alias = "default"
        database.in_atomic_block = nested
        cursor = database.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = flags
        return database, cursor

    def test_each_administrative_capability_and_membership_is_rejected(self):
        for index in range(9):
            flags = [False] * 9
            flags[index] = True
            database, _ = self.database(flags)
            with self.subTest(capability=index), patch.object(guard.transaction, "atomic"):
                self.assertEqual(guard.inspect_runtime_role(database).status, "privileged")

    def test_restricted_role_uses_read_only_transaction(self):
        database, cursor = self.database([False] * 9)
        with patch.object(guard.transaction, "atomic"):
            self.assertEqual(guard.inspect_runtime_role(database).status, "restricted")
        self.assertEqual(cursor.execute.call_args_list[0].args,
                         ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",))
        self.assertEqual(cursor.execute.call_args_list[1].args, (guard.ROLE_SQL,))

    def test_existing_transaction_is_not_reconfigured(self):
        database, cursor = self.database([False] * 9, nested=True)
        with patch.object(guard.transaction, "atomic"):
            self.assertEqual(guard.inspect_runtime_role(database).status, "restricted")
        cursor.execute.assert_called_once_with(guard.ROLE_SQL)

    def test_missing_role_result_fails_closed(self):
        for flags in (None, (), [False] * 8):
            database, _ = self.database(flags)
            with self.subTest(flags=flags), patch.object(guard.transaction, "atomic"):
                self.assertEqual(guard.inspect_runtime_role(database).status, "unverified")

    def test_sqlite_is_explicitly_skipped_without_query(self):
        database = MagicMock(vendor="sqlite")
        self.assertEqual(guard.inspect_runtime_role(database).status, "skip_backend")
        database.cursor.assert_not_called()

    def test_command_rejects_privileged_role(self):
        with patch.object(guard, "inspect_runtime_role", return_value=guard.RuntimeRoleResult("privileged")):
            with self.assertRaisesMessage(CommandError, "administrative capabilities"):
                call_command("check_runtime_database_role", stdout=io.StringIO())

    def test_database_error_is_redacted(self):
        with patch.object(guard, "inspect_runtime_role", side_effect=RuntimeError("private-database-value")):
            with self.assertRaises(CommandError) as raised:
                call_command("check_runtime_database_role", stdout=io.StringIO())
        self.assertEqual(str(raised.exception), "Runtime database role could not be verified.")

    def test_success_message_has_no_database_identity(self):
        output = io.StringIO()
        with patch.object(guard, "inspect_runtime_role", return_value=guard.RuntimeRoleResult("restricted")):
            call_command("check_runtime_database_role", stdout=output)
        self.assertEqual(output.getvalue().strip(), "Runtime database role has no administrative capabilities.")
