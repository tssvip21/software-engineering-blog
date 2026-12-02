"""Measure authenticated Django requests against disposable synthetic SQLite data.

Run with the project's Python environment, without starting a server:
    python scripts/qa/measure_backend.py --output tmp/backend.json
    python scripts/qa/measure_backend.py --compare-source /path/to/baseline/petnote

Each source runs in a fresh subprocess and temporary database. Existing .env,
database URLs, Vercel settings and local data directories are never used. These
numbers cover middleware, queries, calculations and template rendering; they do
not measure a browser, network latency, CDN or production database performance.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import secrets
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, time as wall_time, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo


APP_ROOT = Path(__file__).resolve().parents[2]
FIXED_NOW = datetime(2026, 11, 30, 12, tzinfo=ZoneInfo("Asia/Seoul"))
FIXTURE_VERSION = 1


def identity(name):
    return uuid.uuid5(uuid.NAMESPACE_URL, "petnote-synthetic-benchmark/" + name)


def source_digest(source):
    digest = hashlib.sha256()
    for directory in ("care", "config", "templates", "static/care"):
        for path in sorted((source / directory).rglob("*")):
            if path.suffix not in (".py", ".html", ".css", ".js", ".mjs", ".json"):
                continue
            if "__pycache__" in path.parts:
                continue
            digest.update(path.relative_to(source).as_posix().encode())
            digest.update(b"\0")
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def isolated_environment(directory):
    # Explicit empty values also prevent dotenv's override=False from importing
    # a real database configuration when this script runs in a working checkout.
    for key in ("VERCEL", "VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL", "DATABASE_URL",
                "POSTGRES_HOST", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD",
                "POSTGRES_PORT", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
                "GOOGLE_REDIRECT_URI", "PETNOTE_LOCAL_POSTGRES"):
        os.environ[key] = ""
    os.environ.update({
        "PYTHON_DOTENV_DISABLED": "1",
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "DJANGO_DEBUG": "1",
        "DJANGO_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1",
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(64),
        "CARE_DATA_DIR": str(directory),
        "CARE_DEMO_MODE": "0",
        "CARE_PUBLIC_DEMO": "0",
        "CARE_PUBLIC_DEMO_ENTRY": "0",
        "APP_ORIGIN": "http://testserver",
    })


def seed_fixture(history_count, product_count, rule_count):
    from django.contrib.auth import get_user_model
    from care import services
    from care.models import (Activity, AutomaticRecordRule, Membership, ModuleConfigVersion,
                             ModuleSetting, Product, RecordPreset, Room, Routine,
                             RoutineItem, RoutineVersion)
    from care.modules import SELECTABLE_MODULES
    from care.services import automation
    from care.services.products import nutrition_values, product_snapshot

    user = get_user_model().objects.create_user(username="synthetic-benchmark-owner")
    room = Room.objects.create(id=identity("room"), owner=user, name="속도 검수",
                               species="dog", timezone="Asia/Seoul", size="small")
    member = Membership.objects.create(id=identity("member"), room=room, user=user,
                                        display_name="시연 보호자", role="owner")
    keys = list(SELECTABLE_MODULES)
    ModuleSetting.objects.bulk_create([
        ModuleSetting(room=room, key=key, enabled=True, pinned=True, position=index)
        for index, key in enumerate(keys)
    ])
    ModuleConfigVersion.objects.create(room=room, effective_at=FIXED_NOW-timedelta(days=4000),
        settings={"enabled": keys, "order": keys, "pinned": keys})
    categories = ("meal", "treat", "hygiene", "supply", "medicine")
    products = []
    for index in range(product_count):
        category = categories[index % len(categories)]
        products.append(Product(id=identity(f"product/{index}"), room=room,
            name=f"시연 물품 {index+1:03}", category=category,
            energy=Decimal("380") if category in ("meal", "treat") else None,
            source="합성 검수 자료" if category in ("meal", "treat") else ""))
    Product.objects.bulk_create(products)
    meal_product = next(product for product in products if product.category == "meal")
    treat_product = next(product for product in products if product.category == "treat")
    hygiene_product = next(product for product in products if product.category == "hygiene")

    payloads = {
        "meal": {"food_name": "시연 사료", "quantity": "60", "consumed": "55", "unit": "g"},
        "treat": {"food_name": "시연 간식", "quantity": "5", "consumed": "5", "unit": "g", "reason": "놀이 후"},
        "water": {"kind": "refill", "amount": "200", "unit": "ml", "container": "물그릇"},
        "toilet": {"kind": "stool", "condition": "usual", "detail": ""},
        "walk": {"minutes": "20", "distance": "1.2", "distance_unit": "km"},
        "play": {"kind": "공놀이", "minutes": "15", "reaction": "engaged"},
        "training": {"skill": "기다리기", "minutes": "10", "attempts": "5", "successes": "4"},
        "weight": {"weight": "8", "unit": "kg", "bcs": "5", "bcs_by": "guardian"},
        "hygiene": {"task": "brush", "detail": "빗질"},
        "cleaning": {"target": "bedding", "task": "침구 청소"},
        "medication": {"medicine": "시연 처방 기록", "dose": "1", "unit": "dose", "result": "given"},
        "observation": {"category": "energy", "condition": "usual", "detail": "평소와 같음"},
        "veterinary": {"kind": "checkup", "clinic": "시연 기관", "detail": "정기 기록"},
        "sleep": {"kind": "rest", "minutes": "30"},
        "environment": {"metric": "temperature", "value": "22", "unit": "C", "location": "생활공간"},
        "shedding": {"kind": "fur", "detail": "관찰 기록"},
        "inventory": {"item": "시연 사료 재고", "movement": "set", "quantity": "10000", "unit": "g"},
        "expense": {"item": "시연 구매", "amount": "1000", "currency": "KRW", "category": "food"},
    }
    digest = hashlib.sha256()
    records = []

    def record(module, at, name, index):
        payload = deepcopy(payloads[module])
        payload["_provenance"] = {"source": "manual", "time_basis": "actual"}
        nutrition = {}
        if module in ("meal", "treat"):
            product = meal_product if module == "meal" else treat_product
            payload["product_id"] = str(product.pk)
            nutrition = nutrition_values(payload, product_snapshot(product))
        if module == "weight":
            payload["weight"] = str(Decimal("8") + Decimal(index % 5) / 100)
        ended_at = at + timedelta(minutes=int(payload["minutes"])) if module in ("walk", "play", "training") else None
        row = Activity(id=identity(name), room=room, author=member, performer=member,
            module=module, occurred_at=at, ended_at=ended_at, status="done",
            payload=payload, nutrition=nutrition, client_key=identity("request/" + name))
        records.append(row)
        digest.update(json.dumps({"name": name, "module": module, "at": at.isoformat(),
            "payload": payload, "nutrition": nutrition}, sort_keys=True, ensure_ascii=False).encode())

    # A full module mix is intentional. Stock, sleep and weight history can still
    # be necessary, so the benchmark does not pretend every old row is discardable.
    for index in range(history_count):
        at = FIXED_NOW - timedelta(days=31 + index // 24, hours=index % 24)
        record(keys[index % len(keys)], at, f"history/{index}", index)
    for day in range(1, 15):
        for index, module in enumerate(keys):
            at = FIXED_NOW - timedelta(days=day, hours=4) + timedelta(minutes=index * 3)
            record(module, at, f"recent/{day}/{module}", day)
    for index, module in enumerate(("meal", "water", "walk", "toilet", "hygiene", "observation")):
        record(module, FIXED_NOW-timedelta(hours=1, minutes=index*3), f"today/{module}", index)
    Activity.objects.bulk_create(records, batch_size=250)

    for index in range(rule_count):
        preset = RecordPreset.objects.create(id=identity(f"preset/{index}"), room=room,
            module="meal", title=f"시연 급여 {index+1:02}", product=meal_product,
            data={"food_name": meal_product.name, "quantity": "20", "unit": "g"})
        routine = Routine.objects.create(id=identity(f"routine/{index}"), room=room,
            name=f"시연 루틴 {index+1:02}", at=wall_time(18, index % 60),
            weekdays=list(range(7)), start_date=FIXED_NOW.date(), active=True)
        item = RoutineItem.objects.create(id=identity(f"routine-item/{index}"),
                                          routine=routine, module="meal", preset=preset)
        RoutineVersion.objects.create(routine=routine, effective_on=routine.start_date,
                                       snapshot=services.routine_snapshot(routine))
        automation.configure_rule(member, item.pk, enabled=True, preset_id=preset.pk, now=FIXED_NOW)
    AutomaticRecordRule.objects.filter(room=room).update(last_checked_at=FIXED_NOW)
    room.refresh_from_db()
    return user, room, hygiene_product, {
        "version": FIXTURE_VERSION, "clock": FIXED_NOW.isoformat(), "historical_records": history_count,
        "recent_records": len(records)-history_count, "total_records": len(records),
        "products": product_count, "automatic_rules": rule_count, "all_selectable_modules": keys,
        "record_sha256": digest.hexdigest(),
    }


@contextmanager
def activity_materialization_counter():
    from care.models import Activity
    original = Activity.from_db
    counter = {"count": 0}

    def from_db(cls, db, names, values):
        counter["count"] += 1
        return original(db, names, values)

    with patch.object(Activity, "from_db", classmethod(from_db)):
        yield counter


def benchmark_pages(room, product, *, statistics_last=False):
    from django.urls import reverse

    primary = (
        ("today", reverse("today", args=[room.pk]), {}),
        ("modules", reverse("modules", args=[room.pk]), {}),
        ("records", reverse("records", args=[room.pk]), {}),
        ("overview", reverse("overview", args=[room.pk]), {"days": 7}),
    )
    statistics = (
        ("weight_detail", reverse("module", args=[room.pk, "weight"]), {}),
        ("weight_statistics", reverse("statistics", args=[room.pk, "weight"]), {}),
        ("weight_evidence", reverse("statistics_evidence", args=[room.pk]), {"metric": "weight"}),
        ("walk_evidence", reverse("statistics_evidence", args=[room.pk]), {"metric": "walk_minutes"}),
    )
    management = (
        ("automatic_settings", reverse("automation_settings", args=[room.pk]), {}),
        ("routines", reverse("routines", args=[room.pk]), {}),
        ("supplies", reverse("supplies", args=[room.pk]), {}),
        ("record_entry", reverse("record_entry", args=[room.pk, "hygiene"]), {"product": str(product.pk)}),
    )
    return primary + (management + statistics if statistics_last else statistics + management)


def measure_requests(user, room, product, samples):
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext
    from care.models import Activity

    client = Client()
    client.force_login(user)
    pages = benchmark_pages(room, product)
    original_count = Activity.objects.count()

    def check(page, response):
        if response.status_code != 200:
            raise AssertionError(f"{page} returned HTTP {response.status_code}")
        if "속도 검수" not in response.content.decode():
            raise AssertionError(f"{page} did not render the authenticated fixture room")
        if page == "overview":
            cards = response.context["integrated"]["cards"]
            assert len(cards) == 5 and all(card["has_data"] for card in cards)
            assert response.context["report"]["days"] == 7
            return hashlib.sha256(json.dumps(cards, sort_keys=True, ensure_ascii=False,
                                             default=str).encode()).hexdigest()
        elif page == "record_entry":
            assert "product" in response.context["form"].fields
            assert str(product.pk).encode() in response.content

    result = {}
    for page, url, query in pages:
        check(page, client.get(url, query))
        elapsed, queries, materialized, sizes, semantics = [], [], [], [], []
        for _ in range(samples):
            with activity_materialization_counter() as rows, CaptureQueriesContext(connection) as captured:
                started = time.perf_counter()
                response = client.get(url, query)
                elapsed.append(round((time.perf_counter()-started)*1000, 3))
            semantic = check(page, response)
            if semantic:
                semantics.append(semantic)
            queries.append(len(captured))
            materialized.append(rows["count"])
            sizes.append(len(response.content))
        result[page] = {"median_ms": statistics.median(elapsed), "samples_ms": elapsed,
                        "query_counts": queries, "activity_objects": materialized,
                        "response_bytes": sizes, "status": 200}
        if semantics:
            assert len(set(semantics)) == 1, "Statistics changed across repeated reads"
            result[page]["statistics_sha256"] = semantics[0]
    assert Activity.objects.count() == original_count, "Read benchmark unexpectedly created records"
    return result


def worker(args):
    source = args.source.resolve()
    if not (source / "manage.py").is_file():
        raise ValueError("--source must name a Petnote application directory containing manage.py")
    fingerprint = source_digest(source)
    with tempfile.TemporaryDirectory(prefix="petnote-backend-benchmark-") as temporary:
        isolated_environment(Path(temporary))
        sys.path.insert(0, str(source))
        import django
        django.setup()
        from django.conf import settings
        from django.core.management import call_command
        from django.db import connection, connections
        from django.test import override_settings
        from django.test.utils import setup_test_environment, teardown_test_environment
        from django.utils import timezone

        database = Path(connection.settings_dict["NAME"]).resolve()
        if connection.vendor != "sqlite" or database.parent != Path(temporary).resolve():
            raise RuntimeError("Refusing to benchmark a non-disposable database")
        setup_test_environment()
        try:
            # WhiteNoise only needs an existing root here; assets are not fetched.
            static_root = Path(temporary) / "staticfiles"
            static_root.mkdir()
            with override_settings(STATIC_ROOT=static_root), patch("django.utils.timezone.now", return_value=FIXED_NOW):
                timezone.activate(ZoneInfo("Asia/Seoul"))
                call_command("migrate", interactive=False, verbosity=0, stdout=io.StringIO())
                user, room, product, fixture = seed_fixture(args.history, args.products, args.rules)
                measured = measure_requests(user, room, product, args.samples)
            assert not settings.ON_VERCEL and settings.DEBUG
            if source_digest(source) != fingerprint:
                raise RuntimeError("Source files changed during the benchmark; run again after edits finish")
            return {"label": args.label, "source_sha256": fingerprint,
                "measurement": "Authenticated Django test-client GET; instrumented queries and Activity decoding",
                "excludes": ["network", "browser", "CDN", "production database"],
                "runtime": {"python": platform.python_version(), "django": django.get_version(),
                            "sqlite": sqlite3.sqlite_version},
                "fixture": fixture, "warmup_requests_per_page": 1, "samples_per_page": args.samples,
                "pages": measured}
        finally:
            timezone.deactivate()
            teardown_test_environment()
            connections.close_all()


def run_source(args, source, label):
    command = [sys.executable, str(Path(__file__).resolve()), "--worker", "--source", str(source),
               "--label", label, "--history", str(args.history), "--products", str(args.products),
               "--rules", str(args.rules), "--samples", str(args.samples)]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                               env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=300)
    if completed.returncode:
        raise RuntimeError(f"Benchmark source {label} failed:\n{completed.stderr[-6000:]}")
    return json.loads(completed.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=APP_ROOT)
    parser.add_argument("--compare-source", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--label", default="current")
    parser.add_argument("--history", type=int, default=8000)
    parser.add_argument("--products", type=int, default=50)
    parser.add_argument("--rules", type=int, default=12)
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not (100 <= args.history <= 50000 and 5 <= args.products <= 500
            and 1 <= args.rules <= 50 and 3 <= args.samples <= 31):
        parser.error("Use history 100–50000, products 5–500, rules 1–50 and samples 3–31.")
    if args.worker:
        result = worker(args)
    elif args.compare_source:
        before = run_source(args, args.compare_source, "baseline")
        after = run_source(args, args.source, "current")
        if before["fixture"] != after["fixture"]:
            raise AssertionError("Sources did not receive the same synthetic fixture")
        if (before["pages"]["overview"]["statistics_sha256"]
                != after["pages"]["overview"]["statistics_sha256"]):
            raise AssertionError("The five statistics results changed; inspect correctness before comparing speed")
        comparisons = {}
        for page, original in before["pages"].items():
            current = after["pages"][page]
            comparisons[page] = {"before_ms": original["median_ms"], "after_ms": current["median_ms"],
                "change_percent": round((current["median_ms"] / original["median_ms"] - 1) * 100, 1),
                "before_queries": statistics.median(original["query_counts"]),
                "after_queries": statistics.median(current["query_counts"]),
                "before_activity_objects": statistics.median(original["activity_objects"]),
                "after_activity_objects": statistics.median(current["activity_objects"])}
        result = {"baseline": before, "current": after, "comparison": comparisons}
    else:
        result = run_source(args, args.source, args.label)
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)


if __name__ == "__main__":
    main()
