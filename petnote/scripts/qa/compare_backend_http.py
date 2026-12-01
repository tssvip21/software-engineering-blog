"""Compare authenticated Django GET latency without SQL, ORM or template instrumentation.

    python scripts/qa/compare_backend_http.py --baseline ../old/petnote --output tmp/http.json

The four batches run baseline, current, current, baseline, each in its own process
and disposable SQLite database. Values exclude browsers, networks and production services.
"""
import argparse
import hashlib
import io
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

import measure_backend as bench


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.skip = True

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.skip = False

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.parts.append(" ".join(data.split()))


def worker(source, args):
    source = source.resolve()
    if not (source / "manage.py").is_file():
        raise ValueError("The application directory must contain manage.py.")
    fingerprint = bench.source_digest(source)
    with tempfile.TemporaryDirectory(prefix="petnote-http-benchmark-") as folder:
        directory = Path(folder).resolve()
        bench.isolated_environment(directory)
        sys.path.insert(0, str(source))
        import django
        django.setup()
        from django.core.management import call_command
        from django.db import connection, connections
        from django.test import Client, override_settings
        from django.utils import timezone

        from care.models import Activity

        if connection.vendor != "sqlite" or Path(connection.settings_dict["NAME"]).resolve().parent != directory:
            raise RuntimeError("Refusing to benchmark a non-disposable database.")
        static = directory / "staticfiles"
        static.mkdir()
        try:
            with override_settings(STATIC_ROOT=static, DEBUG=False), patch.object(timezone, "now", new=lambda: bench.FIXED_NOW):
                with redirect_stdout(io.StringIO()):
                    call_command("migrate", interactive=False, verbosity=0)
                    user, room, product, fixture = bench.seed_fixture(args.history, args.products, args.rules)
                client = Client()
                client.force_login(user)
                routes = bench.benchmark_pages(room, product, statistics_last=True)
                pages = {key: {"samples_ms": []} for key, _, _ in routes}
                for repeat in range(args.samples + 1):
                    for key, url, query in routes:
                        started = time.perf_counter()
                        response = client.get(url, query)
                        elapsed_ms = (time.perf_counter() - started) * 1000
                        if response.status_code != 200 or room.name.encode() not in response.content:
                            raise AssertionError(f"{key} did not return the authenticated fixture page.")
                        if repeat:
                            pages[key]["samples_ms"].append(round(elapsed_ms, 3))
                        else:
                            visible = VisibleText()
                            visible.feed(response.content.decode(response.charset))
                            visible.close()
                            pages[key]["visible_sha256"] = hashlib.sha256("\n".join(visible.parts).encode()).hexdigest()
                if Activity.objects.count() != fixture["total_records"]:
                    raise AssertionError("The read benchmark changed the record count.")
        finally:
            connections.close_all()
    if bench.source_digest(source) != fingerprint:
        raise AssertionError("Application sources changed during the benchmark.")
    return {"source_sha256": fingerprint, "fixture_sha256": fixture["record_sha256"], "pages": pages}


def compare(args):
    batches = []
    for label in ("baseline", "current", "current", "baseline"):
        source = args.baseline if label == "baseline" else args.current
        command = [sys.executable, str(Path(__file__).resolve()), "--worker", str(source),
                   "--history", str(args.history), "--products", str(args.products),
                   "--rules", str(args.rules), "--samples", str(args.samples)]
        output = subprocess.check_output(command, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        batches.append({"source": label, **json.loads(output)})
    if len({row["fixture_sha256"] for row in batches}) != 1:
        raise AssertionError("The four fixtures differ.")
    for label in ("baseline", "current"):
        if len({row["source_sha256"] for row in batches if row["source"] == label}) != 1:
            raise AssertionError(f"Application sources changed between {label} batches.")
    comparisons = {}
    for key in batches[0]["pages"]:
        samples = {"baseline": [], "current": []}
        visible_hashes = set()
        for row in batches:
            page = row["pages"][key]
            samples[row["source"]].extend(page["samples_ms"])
            visible_hashes.add(page["visible_sha256"])
        comparisons[key] = {"before_ms": statistics.median(samples["baseline"]),
                            "after_ms": statistics.median(samples["current"]),
                            "same_visible_text": len(visible_hashes) == 1}
    return {"historical_activities": args.history, "products": args.products, "rules": args.rules,
            "samples_per_page_per_batch": args.samples, "batches": batches, "comparison": comparisons}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="Baseline application directory containing manage.py")
    parser.add_argument("--current", type=Path, default=bench.APP_ROOT)
    parser.add_argument("--history", type=int, default=8000)
    parser.add_argument("--products", type=int, default=50)
    parser.add_argument("--rules", type=int, default=12)
    parser.add_argument("--samples", type=int, default=5, help="Measured requests after one warm-up per page and batch")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not (100 <= args.history <= 50000 and 5 <= args.products <= 500 and 1 <= args.rules <= 50 and 1 <= args.samples <= 31):
        parser.error("Use history 100–50000, products 5–500, rules 1–50 and samples 1–31.")
    if not args.worker and not args.baseline:
        parser.error("--baseline is required to compare sources.")
    result = worker(args.worker, args) if args.worker else compare(args)
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)


if __name__ == "__main__":
    main()
