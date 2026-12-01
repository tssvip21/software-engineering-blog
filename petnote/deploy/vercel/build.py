"""Validate the existing runtime and schema without modifying production data."""
import os
import sys
from pathlib import Path


def main():
    if os.environ.get("VERCEL") != "1":
        raise SystemExit("Run this validation in the Vercel build environment.")
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django
    from django.core.management import call_command
    from django.db import connections

    django.setup()
    # A failed or retried build must never apply schema or reference-data changes.
    # Apply planned migrations separately after checking a current backup.
    try:
        for arguments in (
            ("check", "--deploy", "--fail-level", "ERROR"),
            ("check_runtime_database_role",),
            ("migrate", "--check", "--noinput"),
            ("check_data_api_protection",),
        ):
            call_command(*arguments)
    finally:
        # Short-lived build commands must also stop PostgreSQL pool workers.
        for connection in connections.all(initialized_only=True):
            try:
                connection.close()
            finally:
                close_pool = getattr(connection, "close_pool", None)
                if close_pool is not None:
                    close_pool()


if __name__ == "__main__":
    main()
