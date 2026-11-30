"""Verify background writes and persistence against an isolated running demo.

Run prepare, wait for the printed due time plus one worker cycle, run verify,
restart that same local server, then run persisted. No browser request or
catch-up call occurs between setup and the first database assertion.
"""
import argparse
import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import sys
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "verify", "persisted"))
    parser.add_argument("--profile", default="complete-review")
    parser.add_argument("--port", type=int, default=8037)
    args = parser.parse_args()
    from scripts.run_local import configure_environment
    data_dir = configure_environment(demo=True, port=args.port, profile=args.profile)
    import django
    django.setup()
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.core.serializers.json import DjangoJSONEncoder
    from django.db import transaction
    from django.test import Client
    from django.urls import reverse
    from django.utils import timezone
    from care import services
    from care.demo_fixtures import record_data
    from care.forms import RecordForm, RoomForm
    from care.inventory.ledger import ledger, records_for
    from care.models import Activity, AutomaticOccurrence, Product, RecordPreset, Room, Routine, RoutineItem
    from care.services import automation
    assert settings.DEMO_MODE and settings.DEBUG and not settings.PUBLIC_DEMO
    manifest = data_dir / "automatic-runtime-verification.json"

    def digest(room_ids):
        rows = list(Activity.objects.filter(room_id__in=room_ids).order_by("pk").values())
        return hashlib.sha256(json.dumps(rows, cls=DjangoJSONEncoder, sort_keys=True).encode()).hexdigest()

    def save(state):
        manifest.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def stock(room):
        return ledger(records_for(room))["items"][0]["balance"]

    def http_report(room):
        client = Client()
        client.force_login(room.owner)
        cookie = client.cookies[settings.SESSION_COOKIE_NAME].value
        server_cookie_name = "petnote_" + args.profile + "_session"
        url = f"http://127.0.0.1:{args.port}" + reverse("overview", args=[room.pk]) + "?format=json"
        request = Request(url, headers={"Cookie": server_cookie_name + "=" + cookie})
        with urlopen(request, timeout=15) as response:
            assert response.status == 200
            report = json.load(response)
        assert len(report["integrated"]["cards"]) == 5
        return report

    if args.phase == "prepare":
        assert not manifest.exists(), "Use a fresh isolated profile for another run."
        original_rooms = list(Room.objects.values_list("id", flat=True))
        state = {"original_rooms": [str(pk) for pk in original_rooms],
                 "original_records": Activity.objects.count(), "original_digest": digest(original_rooms)}
        with transaction.atomic():
            user = get_user_model().objects.create_user(username="automatic-runtime-" + timezone.now().strftime("%Y%m%d%H%M%S"))
            form = RoomForm({"name": "자동 기록 런타임 검수", "species": "dog", "timezone": "Asia/Seoul", "use_defaults": "on"})
            assert form.is_valid(), form.errors
            room = services.create_room(user, form)
            owner = room.members.get(role="owner")
            room.module_settings.update(enabled=True)
            now = timezone.now().astimezone(ZoneInfo(room.timezone))
            due = (now + timedelta(seconds=45)).replace(microsecond=0)
            product = Product.objects.create(room=room, name="검수용 사료", stock_item="검수 사료 재고", stock_unit="g")
            form = RecordForm(record_data("inventory", item=product.stock_item, movement="in", quantity="100", unit="g", occurred_at=now.isoformat()), room=room, module="inventory", member=owner)
            assert form.is_valid(), form.errors
            services.save_activity(owner, "inventory", form)
            preset = RecordPreset.objects.create(room=room, module="meal", title="고정 10g", product=product,
                                                 data={"quantity": "10", "unit": "g", "food_name": product.name})
            routine = Routine.objects.create(room=room, name="백그라운드 기록 검수", at=due.time().replace(tzinfo=None),
                                             weekdays=list(range(7)), start_date=due.date(), active=True)
            item = RoutineItem.objects.create(routine=routine, module="meal", preset=preset)
            rule = automation.configure_rule(owner, item.pk, enabled=True, preset_id=preset.pk)
            assert not AutomaticOccurrence.objects.filter(rule=rule).exists()
            state.update(room=str(room.pk), rule=str(rule.pk), due_at=due.isoformat(), phase="prepared")
        save(state)
        print(json.dumps({"phase": "prepared", "due_at": state["due_at"], "original_records": state["original_records"],
                          "note": "No HTTP request or explicit worker call has been made."}, ensure_ascii=False))
        return

    state = json.loads(manifest.read_text(encoding="utf-8"))
    room = Room.objects.get(pk=state["room"])
    owner = room.members.get(role="owner")
    occurrences = AutomaticOccurrence.objects.filter(rule_id=state["rule"]).select_related("activity", "rule")
    assert occurrences.count() == 1, "Background server must create exactly one occurrence before verification."
    occurrence = occurrences.get()
    activity = occurrence.activity
    assert activity.payload["_provenance"]["source"] == "automatic"
    assert activity.payload.get("consumed") is None and activity.performer_id is None
    assert digest(state["original_rooms"]) == state["original_digest"], "Original records were modified."
    if args.phase == "verify":
        assert state["phase"] == "prepared"
        assert activity.payload["quantity"] == "10" and stock(room) == Decimal("90")
        before = http_report(room)
        batch, token = automation.preview_bulk(owner, occurrence.rule_id, start=occurrence.day, end=occurrence.day,
                                              changes={"quantity": "20"}, update_future=True)
        assert batch.preview["count"] == 1
        result = automation.apply_bulk(owner, token)
        assert result["count"] == 1
        activity.refresh_from_db()
        version = activity.version
        assert activity.payload["quantity"] == "20" and stock(room) == Decimal("80")
        assert automation.apply_bulk(owner, token) == result
        activity.refresh_from_db()
        assert activity.version == version and stock(room) == Decimal("80")
        after = http_report(room)
        assert after["revision"] > before["revision"]
        state.update(phase="verified", activity=str(activity.pk), version=version, revision=after["revision"],
                     checks={"background_without_page_access": True, "one_occurrence": True,
                             "automatic_not_consumed": True, "stock_once": True, "bulk_correction": True,
                             "retry_idempotent": True, "live_http_report": True, "original_records_unchanged": True})
        save(state)
        print(json.dumps({"phase": state["phase"], "checks": state["checks"]}))
        return

    assert state["phase"] == "verified"
    assert str(activity.pk) == state["activity"] and activity.version == state["version"]
    assert activity.payload["quantity"] == "20" and stock(room) == Decimal("80")
    assert http_report(room)["revision"] == state["revision"]
    # Hide this script's fixture after restart verification; retain its audit evidence.
    rule = occurrence.rule
    automation.configure_rule(owner, rule.item_id, enabled=False, expected_version=rule.version)
    room.archived_at = timezone.now()
    room.save(update_fields=["archived_at"])
    assert digest(state["original_rooms"]) == state["original_digest"]
    state["phase"] = "persisted"
    state["checks"].update(restart_persistence=True, no_duplicate_after_restart=True, qa_room_archived=True)
    save(state)
    print(json.dumps({"phase": state["phase"], "checks": state["checks"]}))


if __name__ == "__main__":
    main()
