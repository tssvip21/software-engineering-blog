"""Prepare reversible, table-specific SQL for direct Data API management grants."""
import json
import re
from collections import defaultdict

ROLES = ("anon", "authenticated")
PRIVILEGES = ("REFERENCES", "TRIGGER", "TRUNCATE")
NAME = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")


def inventory_sql(tables):
    names = sorted(set(tables))
    if not names or any(not NAME.fullmatch(name) for name in names):
        raise ValueError("Invalid or empty managed table set.")
    array = "ARRAY[" + ",".join("'" + name + "'" for name in names) + "]"
    return f"""
        WITH t AS (
            SELECT c.oid, c.relname, c.relacl, pg_get_userbyid(c.relowner) AS owner
            FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind IN ('r','p') AND c.relname=ANY({array})
        ), grants AS (
            SELECT t.relname, r.rolname, pg_get_userbyid(a.grantor) AS grantor,
                   a.privilege_type, a.is_grantable
            FROM t CROSS JOIN LATERAL aclexplode(t.relacl) a JOIN pg_roles r ON r.oid=a.grantee
            WHERE r.rolname IN ('anon','authenticated') AND a.privilege_type IN ('REFERENCES','TRIGGER','TRUNCATE')
        )
        SELECT jsonb_build_object(
            'tables', COALESCE((SELECT jsonb_object_agg(relname,owner) FROM t),'{{}}'::jsonb),
            'roles', ARRAY(SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated') ORDER BY rolname),
            'grants', COALESCE((SELECT jsonb_agg(jsonb_build_array(relname,rolname,grantor,privilege_type,is_grantable)
                            ORDER BY relname,rolname,grantor,privilege_type,is_grantable) FROM grants),'[]'::jsonb)
        ) AS state
    """.strip()


def plan_sql(tables, state, operator):
    """Refuse partial inventories, grant options and grants recorded under another identity."""
    if (not NAME.fullmatch(operator) or set(state["tables"]) != set(tables) or tuple(state["roles"]) != ROLES
            or any(not NAME.fullmatch(owner) for owner in state["tables"].values())):
        raise ValueError("The table or role inventory is incomplete.")
    groups = defaultdict(set)
    for table, role, grantor, privilege, grantable in state["grants"]:
        if (grantor != operator or state["tables"].get(table) != operator or role not in ROLES
                or grantable or privilege not in PRIVILEGES):
            raise ValueError("Unexpected grant owner, privilege or grant option. Review manually.")
        groups[table, role].add(privilege)
    if not groups:
        raise ValueError("No direct management grants to plan.")
    inventory = inventory_sql(tables)
    cleaned = {**state, "grants": []}

    def render(undo):
        expected, final = (cleaned, state) if undo else (state, cleaned)
        def literal(value):
            return "'" + json.dumps(value, ensure_ascii=True, separators=(",", ":")).replace("'", "''") + "'::jsonb"
        commands = []
        for (table, role), privileges in sorted(groups.items()):
            grants = ",".join(sorted(privileges))
            if undo:
                commands.append(f'GRANT {grants} ON TABLE public."{table}" TO "{role}";')
            else:
                commands.append(f'REVOKE {grants} ON TABLE public."{table}" FROM "{role}" RESTRICT;')
        lines = "\n    ".join(commands)
        return f"""BEGIN;
SET LOCAL statement_timeout='15s';
SET LOCAL lock_timeout='3s';
DO $petnote_acl$
BEGIN
    PERFORM set_config('search_path', 'pg_catalog', true);
    IF current_user <> '{operator}' OR NOT pg_try_advisory_xact_lock(721449619013) THEN
        RAISE EXCEPTION 'Unexpected role or concurrent maintenance';
    END IF;
    IF ({inventory}) IS DISTINCT FROM {literal(expected)} THEN
        RAISE EXCEPTION 'Managed table inventory or direct privileges changed';
    END IF;
    {lines}
    IF ({inventory}) IS DISTINCT FROM {literal(final)} THEN
        RAISE EXCEPTION 'Expected direct privileges were not confirmed';
    END IF;
END
$petnote_acl$;
COMMIT;
"""

    return render(False), render(True)
