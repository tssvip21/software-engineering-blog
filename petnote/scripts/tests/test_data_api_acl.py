"""Exact, reversible SQL plans for privileges granted directly to Data API roles."""
import unittest

from deploy.data_api_acl import ROLES, inventory_sql, plan_sql


class DataApiPlanTests(unittest.TestCase):
    tables = ["care_room", "auth_user"]

    def state(self, *grants):
        return {"tables": dict.fromkeys(self.tables, "postgres"), "roles": list(ROLES), "grants": list(grants)}

    def test_plan_recreates_only_observed_grants(self):
        first = ["care_room", "anon", "postgres", "TRIGGER", False]
        second = ["care_room", "anon", "postgres", "TRUNCATE", False]
        third = ["auth_user", "authenticated", "postgres", "REFERENCES", False]
        forward, rollback = plan_sql(self.tables, self.state(third, first, second), "postgres")
        self.assertIn('REVOKE TRIGGER,TRUNCATE ON TABLE public."care_room" FROM "anon" RESTRICT;', forward)
        self.assertIn('GRANT REFERENCES ON TABLE public."auth_user" TO "authenticated";', rollback)
        for script in (forward, rollback):
            self.assertTrue(script.startswith("BEGIN;"))
            self.assertTrue(script.endswith("COMMIT;\n"))
            self.assertIn("current_user <> 'postgres'", script)
            self.assertEqual(script.count("IS DISTINCT FROM"), 2)
            self.assertIn("pg_try_advisory_xact_lock", script)
            self.assertNotIn("DEFAULT PRIVILEGES", script)
            self.assertNotIn("CASCADE", script)

    def test_incomplete_inventory_or_unexpected_privilege_requires_manual_review(self):
        base = ["care_room", "anon", "postgres", "TRIGGER", False]
        cases = (self.state(), {**self.state(base), "roles": ["anon"]},
                 {**self.state(base), "tables": {"care_room": "postgres"}})
        for index, value in enumerate(("other_table", "other_role", "other_owner", "DELETE", True)):
            row = base.copy()
            row[index] = value
            cases += (self.state(row),)
        for state in cases:
            with self.subTest(state=state), self.assertRaises(ValueError):
                plan_sql(self.tables, state, "postgres")

    def test_sql_identifiers_are_validated(self):
        for tables in ([], ["care_room; select"], ['a"b'], ["A" * 64]):
            with self.subTest(tables=tables), self.assertRaises(ValueError):
                inventory_sql(tables)
        state = self.state(["care_room", "anon", "postgres", "TRUNCATE", False])
        with self.assertRaises(ValueError):
            plan_sql(self.tables, state, "postgres'")
