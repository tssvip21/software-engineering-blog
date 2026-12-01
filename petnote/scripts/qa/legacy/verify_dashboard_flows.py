"""Cross-feature UI regression checks in a separate copy, never the review or original DB."""
from verify_module_statistics_flows import main as run_checks


def main():
    return run_checks(phase='phase5', port=8020, drag_edge=True)


if __name__ == "__main__":
    raise SystemExit(main())
