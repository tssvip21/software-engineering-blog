"""Focused Firefox compatibility checks against a running, local-only review server."""
from verify_module_statistics_firefox import main as run_checks


def main():
    return run_checks(phase="phase5-round2", default_port=8021)


if __name__ == "__main__":
    raise SystemExit(main())
