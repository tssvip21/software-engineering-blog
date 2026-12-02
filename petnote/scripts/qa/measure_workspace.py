"""Compare synthetic room lookup, group editing, breed selection and guest dashboard reads."""
import argparse
import inspect
import json
import statistics
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

from measure_backend import FIXED_NOW, isolated_environment


def measure(name, operation, samples):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from measure_backend import activity_materialization_counter

    elapsed = []
    for index in range(samples + 3):
        start = time.perf_counter()
        operation(index)
        duration = 1000 * (time.perf_counter() - start)
        if index >= 3:
            elapsed.append(duration)
    with CaptureQueriesContext(connection) as queries, activity_materialization_counter() as rows:
        operation(samples + 3)
    return {"workload": name, "runs": samples, "median_ms": round(statistics.median(elapsed), 3),
            "p95_ms": round(sorted(elapsed)[int(0.95 * (samples - 1))], 3),
            "queries": len(queries), "activity_models": rows["count"]}


def run(rooms_n, moves_n, samples):
    from django.contrib.auth import get_user_model
    from django.test import RequestFactory
    from care.breeds import picker_data
    from care.models import Activity, Membership, ModuleGroup, Product, Room
    from care.presentation.dashboard import board_records
    from care.services import get_room
    from care.services.organization import save_groups
    from care.services.profiles import PetProfileForm

    user = get_user_model().objects.create_user(username="workspace-fixture-owner")
    rooms = Room.objects.bulk_create([Room(owner=user, name=f"공간 {i:04}", species="dog") for i in range(rooms_n)])
    members = Membership.objects.bulk_create([Membership(room=r, user=user, role="owner") for r in rooms])
    room, owner = rooms[-1], members[-1]
    guest = Membership.objects.create(room=room, user=get_user_model().objects.create_user("workspace-fixture-reader"),
                                      role="guest", display_name="검수 구성원")
    before = ModuleGroup.objects.bulk_create([ModuleGroup(room=room, name=f"그룹 {i}", keys=["water"], position=i)
                                              for i in range(20)])
    groups = [{"id": str(row.pk), "name": row.name, "keys": row.keys} for row in before]
    version = room.groups_version
    Product.objects.create(room=room, name="제한 물품", category="medicine", stock_item="제한 품목", stock_unit="piece")
    Activity.objects.bulk_create([Activity(room=room, author=owner, module="inventory", status="done",
        occurred_at=FIXED_NOW - timedelta(days=10, seconds=i),
        payload={"item": "공용 품목" if i % 4 == 0 else "제한 품목", "movement": "set", "quantity": "4", "unit": "piece"})
        for i in range(moves_n)], batch_size=250)
    request_factory = RequestFactory()
    scope = {"navigation": False} if "navigation" in inspect.signature(get_room).parameters else {}

    def lookup(_):
        request = request_factory.get("/")
        request.user, request.session = user, {}
        saved, membership = get_room(request, room.pk, **scope)
        assert saved.pk == room.pk and membership.pk == owner.pk

    def swap(index):
        nonlocal version
        values = [{**row, "name": groups[(i + index % 2) % len(groups)]["name"]} for i, row in enumerate(groups)]
        result = save_groups(owner, {"version": version, "groups": values})
        assert [r["name"] for r in result["groups"]] == [r["name"] for r in values]
        version = result["version"]

    def board(_):
        records = board_records(guest, module="inventory")
        assert len(records) >= 6 and all(row.payload["item"] == "공용 품목" for row in records)

    for name, operation in (("one_room", lookup), ("20_group_names", swap), ("breed_picker", lambda _: picker_data()),
                            ("registration_form", lambda _: PetProfileForm()), ("guest_stock_preview", board)):
        print(json.dumps(measure(name, operation, samples), ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--samples", type=int, default=21)
    parser.add_argument("--rooms", type=int, default=150)
    parser.add_argument("--movements", type=int, default=4000)
    args = parser.parse_args()
    if not (args.project / "manage.py").is_file() or min(args.samples, args.rooms) < 1 or args.movements < 21:
        parser.error("Specify a PetNote checkout, positive sample and room counts, and at least 21 movements.")
    sys.path.insert(0, str(args.project.resolve()))
    with tempfile.TemporaryDirectory() as data:
        isolated_environment(Path(data))
        import django
        django.setup()
        from django.core.management import call_command
        from django.utils import timezone
        from unittest.mock import patch
        call_command("migrate", verbosity=0, interactive=False)
        with patch.object(timezone, "now", new=lambda: FIXED_NOW):
            run(args.rooms, args.movements, args.samples)


if __name__ == "__main__":
    main()
