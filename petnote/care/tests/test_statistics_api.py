from datetime import date, datetime, time, timedelta
from decimal import Decimal
from statistics import median
from unittest.mock import patch
from zoneinfo import ZoneInfo
from uuid import uuid4

from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from care.demo_fixtures import record_data
from care.models import Activity
from care.modules import MODULES, SELECTABLE_MODULES
from care.reporting.integrated import clock_center, clock_distance
from care.reporting.module_reports import build_report

from .test_functional import CareCase
from care.tests.periods_helpers import RollingPeriods


class StatisticsApiTests(RollingPeriods, CareCase):
    end = date(2026, 11, 18)

    def stats(self, module=None, **query):
        if module is None:
            return self.client.get(reverse("api_v1:statistics", args=[self.room.pk]), query)
        return self.client.get(reverse("api_v1:statistics-module", args=[self.room.pk, module]), query)

    def create(self, module, day, payload, hour=12, **kwargs):
        return Activity.objects.create(room=self.room, author=self.owner, module=module, payload=payload,
                                       occurred_at=datetime.combine(day, time(hour), ZoneInfo(self.room.timezone)), **kwargs)

    def test_five_cards_raw_values_evidence_and_custom_day_windows(self):
        before = self.create("weight", self.end - timedelta(days=2), {"weight": 5000, "unit": "g"})
        after = self.create("weight", self.end, {"weight": 5.25, "unit": "kg"})
        self.create("weight", self.end, {"weight": 7, "unit": "kg"}, hour=14, voided=True)
        request = {"start": self.end - timedelta(days=1), "end": self.end}
        data = self.stats(**request).json()["data"]
        self.assertEqual([c["key"] for c in data["cards"]], ["weight", "balance", "pattern", "condition", "care"])
        self.assertEqual(data["period"]["previous_end"], before.occurred_at.date().isoformat())
        self.assertEqual(data["cards"][0]["value"], 5.25)
        self.assertEqual(data["cards"][0]["weight_benchmarks"]["period"]["median_kg"], 5.25)
        self.assertEqual(data["chart_data"]["weight"], [None, 5, None, 5.25])
        evidence = self.client.get(reverse("api_v1:statistics-card-evidence", args=[self.room.pk, "weight"]), request).json()["data"]
        self.assertEqual({r["id"] for r in evidence["records"]}, {str(after.pk), str(before.pk)})
        self.assertEqual({r["id"] for r in evidence["records"]}, set(data["cards"][0]["evidence_ids"]))
        module = self.stats("weight", **request).json()["data"]
        self.assertEqual(module["primary"]["value"], 5.25)
        self.assertEqual(self.client.get(data["cards"][0]["evidence_url"]).json()["data"], evidence)
        self.assertEqual(self.client.get(data["modules_url"]).json()["data"]["period"], data["period"])
        metric = module["comparisons"][0]
        self.assertEqual((metric["previous"]["value"], metric["current"]["value"], metric["change"]["value"]), (5, 5.25, .25))
        self.assertFalse(metric["total_applicable"])
        self.assertIsNone(metric["current"]["total"])

    def test_empty_each_module_and_date_validation(self):
        for key in SELECTABLE_MODULES:
            with self.subTest(module=key):
                response = self.stats(key, days=7, end=self.end)
                self.assertEqual(response.status_code, 200, response.content[:150])
                self.assertEqual(response.json()["data"]["count"], 0)
        for query in ({"days": 8}, {"start": "2026-11-05"}, {"days": "7", "start": "2026-11-06", "end": self.end},
                      {"end": "2100-01-01"}, {"start": "2020-11-06", "end": self.end}, {"end": "not-a-date"}):
            with self.subTest(query=query):
                self.assertEqual(self.stats(**query).status_code, 422)

    def test_current_day_cutoff_and_notice_follow_the_room_clock_across_drilldowns(self):
        zone = ZoneInfo(self.room.timezone)
        local_now = datetime.combine(self.end, time(0, 30), zone)
        query = {"start": self.end, "end": self.end}
        measured = self.create("weight", self.end, {"weight": 5, "unit": "kg"}, hour=0)
        later = self.create("weight", self.end, {"weight": 6, "unit": "kg"}, hour=1)
        with patch("django.utils.timezone.now", return_value=local_now.astimezone(ZoneInfo("UTC"))):
            overview = self.stats(**query).json()["data"]
            module = self.stats("weight", **query).json()["data"]
            card = next(item for item in overview["cards"] if item["key"] == "weight")
            endpoints = (overview["modules_url"], card["evidence_url"], module["comparisons"][0]["evidence_url"])
            for url in endpoints:
                self.assertEqual(self.client.get(url).json()["data"]["period"], overview["period"])
            self.assertEqual(module["period"], overview["period"])
            past = self.stats().json()["data"]["period"]

        self.assertTrue(overview["period"]["includes_today"])
        self.assertEqual(overview["period"]["as_of"], local_now.isoformat())
        self.assertIn("이전 기간과의 차이", overview["period"]["partial_day_note"])
        self.assertEqual(card["value"], 5)
        self.assertIn(str(measured.pk), card["evidence_ids"])
        self.assertNotIn(str(later.pk), card["evidence_ids"])
        self.assertFalse(past["includes_today"])
        self.assertIsNone(past["partial_day_note"])
        self.assertEqual(past["end"], (self.end - timedelta(days=1)).isoformat())
        self.assertEqual(past["as_of"], datetime.combine(self.end, time.min, zone).isoformat())

    def test_disabled_and_private_do_not_contribute_to_overview(self):
        withheld = self.create("medication", self.end, {"medicine": "비공개", "result": "given", "unit": "dose"})
        disabled = self.create("drink", self.end, {"amount": 0, "unit": "ml"})
        self.room.module_settings.filter(key="drink").update(enabled=False)
        self.client = self.client_for(self.guest)
        result = self.stats(end=self.end)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn(str(withheld.pk), result.content.decode())
        self.assertNotIn(str(disabled.pk), result.content.decode())
        self.assertNotIn("비공개", result.content.decode())
        self.assertEqual(self.stats("medication", end=self.end).status_code, 403)
        drilldown = "api_v1:statistics-metric-evidence"
        self.assertEqual(self.client.get(reverse(drilldown, args=[self.room.pk, "medication", "private"])).status_code, 403)
        self.assertEqual(self.client.get(reverse(drilldown, args=[self.room.pk, "drink", "water_measured"])).status_code, 404)
        self.assertEqual(self.client.get(reverse("api_v1:statistics-card-evidence", args=[self.room.pk, "absent"])).status_code, 404)
        detail = self.stats("drink", end=self.end).json()["data"]
        self.assertFalse(detail["module"]["enabled"])
        self.assertEqual(detail["count"], 1)
        self.assertEqual(detail["comparisons"], [])
        self.assertEqual(self.client.get(reverse("api_v1:statistics", args=[self.other_room.pk])).status_code, 404)

    def test_precise_chart_uses_numeric_observation_and_keeps_missing(self):
        self.create("meal", self.end - timedelta(days=1), {"unit": "g", "consumed": "0", "quantity": 1})
        self.create("meal", self.end, {"unit": "g", "consumed": "0.001", "quantity": 1})
        data = self.stats(start=self.end, end=self.end).json()["data"]
        self.assertEqual(data["chart_data"]["balance"][0][1:3], [[0], [.001]])
        self.assertEqual(data["chart_data"]["eat"], [0, .001])
        empty = self.stats("water", start=self.end, end=self.end).json()["data"]
        self.assertIsNone(empty["primary"]["value"])
        self.assertTrue(all(p["value"] is None for chart in empty["charts"] for p in chart["points"]))

    def test_recent_three_weights_and_metric_evidence_have_independent_period_scopes(self):
        oldest = self.create("weight", self.end - timedelta(days=30), {"weight": "4.9", "unit": "kg"})
        previous = self.create("weight", self.end - timedelta(days=1), {"weight": "5", "unit": "kg"})
        latest = self.create("weight", self.end, {"weight": "5.123456", "unit": "kg"})
        query = {"start": self.end, "end": self.end}
        card = self.stats(**query).json()["data"]["cards"][0]
        benchmarks = card["weight_benchmarks"]
        self.assertEqual(card["value"], 5.123456)
        self.assertEqual(set(card["evidence_ids"]), {str(a.pk) for a in (oldest, previous, latest)})
        self.assertEqual([m["in_period"] for m in benchmarks["recent_measurements"]], [False, False, True])
        self.assertEqual(benchmarks["recent_change"],
                         {"delta_kg": .123456, "interval_days": 1, "three_day_direction": "increase"})
        metric_url = reverse("api_v1:statistics-metric-evidence", args=[self.room.pk, "weight", "weight"])
        evidence = self.client.get(metric_url, query).json()["data"]
        self.assertEqual(evidence["periods"]["current"]["evidence_ids"], [str(latest.pk)])
        self.assertEqual(evidence["periods"]["previous"]["evidence_ids"], [str(previous.pk)])
        self.assertNotIn(str(oldest.pk), str(evidence))
        self.assertEqual(list(self.client.get(metric_url, {**query, "side": "current"}).json()["data"]["periods"]), ["current"])
        self.assertEqual(self.client.get(metric_url, {**query, "side": "recent"}).status_code, 422)
        self.create("weight", self.end, {"weight": "5.2", "unit": "kg"}, hour=14)
        after = self.stats(**query).json()["data"]["cards"][0]["weight_benchmarks"]
        self.assertIsNone(after["recent_change"]["three_day_direction"])
        self.assertEqual(after["period"]["measurement_days"], 1)

    def test_completed_activity_stays_on_start_day_in_either_comparison_period(self):
        next_day = self.end + timedelta(days=1)
        midnight = datetime.combine(next_day, time.min, ZoneInfo(self.room.timezone))
        for module, extra in (("walk", 0), ("play", 20), ("training", 5)):
            with self.subTest(module=module):
                duration = 60 + extra
                payload = {"minutes": duration}
                if module == "walk":
                    payload.update(distance="1.5", distance_unit="km")
                row = self.create(module, self.end, payload, hour=23,
                                  ended_at=midnight + timedelta(minutes=extra))
                first = self.stats(module, start=self.end, end=self.end).json()["data"]
                second = self.stats(module, start=next_day, end=next_day).json()["data"]
                self.assertEqual((first["primary"]["value"], first["count"], second["count"]),
                                 (duration, 1, 0))
                previous = {m["key"]: m["previous"] for m in second["comparisons"]}
                for metric in first["comparisons"]:
                    current = metric["current"]
                    self.assertEqual(current, previous[metric["key"]])
                    self.assertEqual(current["evidence_ids"], [str(row.pk)])
                    self.assertEqual(current["value"], 1.5 if metric["key"] == "walk_distance" else duration)

    def test_walk_distance_omits_partial_gps_and_unknown_units_in_each_reader(self):
        confirmed = self.create("walk", self.end, {"minutes": "12", "distance": 1250, "distance_unit": "m"})
        partial = self.create("walk", self.end, {"minutes": "5", "distance": 9, "distance_unit": "km", "_gps": {"complete": False}})
        self.create("walk", self.end - timedelta(days=1), {"minutes": "7", "distance": 90})
        query = {"start": self.end - timedelta(days=1), "end": self.end}
        data = self.stats("walk", **query).json()["data"]
        metric = next(m for m in data["metrics"] if m["key"] == "known_walk_distance")
        chart = next(c for c in data["charts"] if c["unit"] == "km")
        self.assertEqual(metric["value"], 1.25)
        self.assertEqual([d["value"] for d in chart["points"]], [None, 1.25])
        comparison = next(m for m in data["comparisons"] if m["key"] == "walk_distance")
        self.assertEqual(comparison["current"]["partial_days"], 2)
        self.assertIsNone(comparison["current"]["value"])
        self.assertEqual({item["id"] for item in data["evidence"] if item["date"] == self.end.isoformat()},
                         {str(confirmed.pk), str(partial.pk)})

    def test_detail_and_comparison_use_observed_end_and_skip_unfinished_sleep(self):
        today = timezone.localdate()
        at = datetime.combine(today, time(8), ZoneInfo(self.room.timezone))
        row = self.create("sleep", today, {"kind": "rest", "minutes": "10"}, hour=8,
                          ended_at=at + timedelta(minutes=45))
        self.create("sleep", today, {"kind": "rest", "minutes": "600"}, hour=11)
        data = self.stats("sleep", start=today, end=today).json()["data"]
        self.assertEqual(data["primary"]["value"], 45)
        self.assertEqual(data["comparisons"][0]["current"]["value"], 45)
        self.assertEqual(data["comparisons"][0]["current"]["evidence_ids"], [str(row.pk)])

    def test_every_module_repeated_save_date_edit_and_cancel(self):
        from care import services
        from care.reporting.daily_grid import recent_days
        from django.db import transaction

        day, prior = self.end, self.end - timedelta(days=1)
        grid_keys = {"meal": ("meal_g", "60", "120"), "treat": ("treat_g", "8", "16"),
                     "drink": ("water_ml", "210", "420"), "weight": ("weight", "8.4", "8.4"),
                     "sleep": ("rest_min", "40", "80"), "training": ("activity_min", "8", "16"),
                     "walk": ("activity_min", "25", "50"), "play": ("activity_min", "15", "30")}
        cards = {"balance": ("meal", "treat", "walk", "play", "training", "sleep"),
                 "pattern": ("meal", "treat", "walk", "play", "training", "sleep"),
                 "condition": ("drink", "toilet", "observation", "environment", "shedding"),
                 "care": ("water", "medication", "veterinary", "cleaning", "hygiene", "grooming"),
                 "weight": ("weight",)}

        def verify(module, expected, moved=()):
            for date_key, records in ((day, expected), (prior, moved)):
                data = self.stats(module, start=date_key, end=date_key).json()["data"]
                self.assertEqual(data["count"], len(records))
                self.assertCountEqual([r["id"] for r in data["evidence"]], [str(r.pk) for r in records])
            grid = recent_days(self.owner, day)["rows"]
            if module in grid_keys:
                key, single, double = grid_keys[module]
                self.assertEqual(grid[key]["values"], {day: double if len(expected) == 2 else single,
                                                        **({prior: single} if moved else {})})
            if module in cards["pattern"]:
                self.assertEqual(grid["count_" + module]["values"], {
                    day: f"{len(expected)}회", **({prior: "1회"} if moved else {})})
            report = build_report(self.owner, end=day, period_start=day)
            self.assertEqual(report["record_count"], len(expected))
            for card in report["integrated"]["cards"]:
                if module in cards[card["key"]]:
                    relevant = expected if card["key"] == "care" else (*expected, *moved)
                    self.assertCountEqual(card["evidence_ids"], [str(r.pk) for r in relevant], card["key"])

        for module in MODULES:
            with self.subTest(module=module), transaction.atomic():
                first = self.make(module, occurred_at=f"{day}T08:00")
                second = self.make(module, occurred_at=f"{day}T10:00")
                verify(module, (first, second))
                form = self.form(module, instance=second, occurred_at=f"{prior}T10:00")
                self.assertTrue(form.is_valid(), form.errors.as_json())
                changed, _ = services.save_activity(self.owner, module, form, second.pk)
                verify(module, (first,), (changed,))
                services.cancel_activity(self.owner, changed.pk, changed.version, "중복")
                verify(module, (first,))
                transaction.set_rollback(True)

    def test_saved_records_all_modules_and_legacy_keys_are_readable(self):
        for module in MODULES:
            with self.subTest(module=module):
                record = self.make(module, occurred_at=self.end.isoformat() + "T09:00", status="done")
                response = self.stats(module, end=self.end)
                self.assertEqual(response.status_code, 200, response.content[:200])
                data = response.json()["data"]
                self.assertEqual(data["module"]["key"], module)
                self.assertEqual(data["count"], 1)
                self.assertTrue(all(m["key"] for m in data["metrics"]))
                self.assertEqual([(r["id"], r["source"]) for r in data["evidence"]], [(str(record.pk), "observed")])
                self.assertNotIn("note", data["evidence"][0])

    def test_registered_korean_breeds_flow_through_real_profile_and_record_endpoints(self):
        expected = (
            ("cat", "코숏", "cat-korean-shorthair", "female", "medium", (3.5, 5), (15, 5.27)),
            ("dog", "진도개", "dog-korean-jindo-dog", "male", "medium", (18, 23), None),
            ("dog", "몰티즈", "dog-maltese", "female", "small", (1.8, 3.2), (50, 3.8)),
            ("dog", "포메", "dog-pomeranian", "male", "small", (1.4, 3.2), (47, 3.4)),
            ("dog", "푸들 토이", "dog-poodle-toy", "female", "small", (2, 3), (45, 3.9)),
        )
        for species, alias, key, sex, size, interval, observation in expected:
            with self.subTest(breed=key):
                schema = self.client.get(reverse("api_v1:room-create-schema")).json()["data"]
                breeds = self.client.get(schema["breeds_url"], {"species": species}).json()["data"]["breeds"]
                found = next(b for b in breeds if alias in b["aliases"])
                self.assertEqual(found["key"], key)
                form = {"request_token": str(uuid4()), "name": "품종 연동 검증", "species": species, "sex": sex,
                        "breed_key": found["key"], "maturity": "adult", "size_origin": "auto", "use_defaults": True}
                created = self.client.post(reverse("api_v1:rooms"), form, content_type="application/json")
                self.assertEqual(created.status_code, 201, created.content[:300])
                room = created.json()["data"]["id"]
                info = self.client.get(reverse("api_v1:profile", args=[room])).json()["data"]["values"]
                self.assertEqual((info["breed_key"], info["size"], info["size_origin"]), (key, size, "auto"))
                fields = record_data("weight", weight="5", unit="kg", occurred_at=self.end.isoformat() + "T09:00")
                result = self.client.post(reverse("api_v1:records", args=[room]),
                    {"request_token": fields.pop("client_key"), "module": "weight", "fields": fields},
                    content_type="application/json")
                self.assertEqual(result.status_code, 201, result.content[:300])
                record = result.json()["data"]["record"]
                for slug, args in (("statistics", [room]), ("statistics-module", [room, "weight"])):
                    data = self.client.get(reverse("api_v1:" + slug, args=args), {"end": self.end}).json()["data"]
                    facts = (data["cards"][0] if slug == "statistics" else data)["weight_benchmarks"]
                    self.assertEqual(facts["period"]["evidence_ids"], [record["id"]])
                    self.assertEqual(facts["period"]["median_kg"], 5)
                    ref = facts["external"]
                    self.assertEqual(ref["region"], "KR")
                    self.assertEqual((ref["low_kg"], ref["high_kg"]), interval)
                    self.assertEqual(ref["profile"]["breed_key"], key)
                    if observation:
                        study = ref["observation"]
                        self.assertEqual((study["statistic"], study["n"], study["value_kg"]), ("mean", *observation))
                        self.assertIn("동물병원", study["population"])
                        self.assertTrue(study["caveat"])
                    else:
                        self.assertIsNone(ref["observation"])
                if observation and species == "dog":
                    rendered = self.client.get(reverse("module", args=[room, "weight"]))
                    self.assertContains(rendered, f"조사 개체의 평균 {observation[1]} kg")
                    self.assertContains(rendered, f"{observation[0]}마리")
                    self.assertContains(rendered, "2016년 7월~2021년 4월")
                    self.assertContains(rendered, "https://he01.tci-thaijo.org/index.php/tjvm/article/view/261504")
                form.update(request_token=str(uuid4()), maturity="growing", version=1)
                saved = self.client.post(reverse("api_v1:profile", args=[room]), form, content_type="application/json")
                self.assertEqual(saved.status_code, 200, saved.content[:300])
                facts = self.client.get(reverse("api_v1:statistics", args=[room]), {"end": self.end}).json()["data"]["cards"][0]["weight_benchmarks"]
                self.assertFalse(facts["external"]["available"])
                self.assertIsNone(facts["external"]["observation"])
                self.assertEqual(facts["period"]["median_kg"], 5)

    def test_toy_poodle_study_stays_with_its_breed_and_personal_median_survives_unknown_size(self):
        self.create("weight", self.end, {"weight": 6, "unit": "kg"})
        profile_url = reverse("api_v1:profile", args=[self.room.pk])
        for key in ("dog-poodle", "dog-poodle-miniature", "dog-poodle-standard", "dog-maltipoo", "mixed", "unknown"):
            with self.subTest(breed=key):
                profile = self.client.get(profile_url).json()["data"]
                form = {**profile["values"], "breed_key": key, "size": "", "size_origin": "manual",
                        "maturity": "adult", "request_token": str(uuid4()), "version": profile["version"]}
                response = self.client.post(profile_url, form, content_type="application/json")
                self.assertEqual(response.status_code, 200, response.content[:300])
                saved = self.client.get(profile_url).json()["data"]["values"]
                self.assertEqual(saved["breed_key"], key)
                facts = self.stats(end=self.end).json()["data"]["cards"][0]["weight_benchmarks"]
                self.assertIsNone(facts["external"]["observation"])
                self.assertEqual(facts["period"]["median_kg"], 6)

    def test_module_index_shares_period_metric_and_filters_hidden_modules(self):
        for day in (self.end - timedelta(days=1), self.end):
            self.create("weight", day, {"weight": "5", "unit": "kg"})
            self.create("walk", day, {"minutes": "5", "distance": "25", "distance_unit": "m"})
        self.room.module_settings.filter(key="sleep").update(enabled=False)
        self.client = self.client_for(self.guest)
        response = self.client.get(reverse("api_v1:statistics-modules", args=[self.room.pk]),
                                   {"start": self.end, "end": self.end})
        self.assertEqual(response.status_code, 200, response.content[:300])
        data = response.json()["data"]
        items = {item["key"]: item for item in data["modules"]}
        self.assertEqual((items["weight"]["headline_value"], items["weight"]["unit"]), (5, "kg"))
        self.assertTrue({"sleep", "medication", "veterinary", "expense"}.isdisjoint(items))
        relation = next(r for r in data["relations"] if r["key"] == "activity-weight")
        self.assertFalse(relation["available"])
        self.assertEqual({fact["key"] for fact in relation["facts"]}, {"weight", "walk_minutes"})
        self.assertEqual(relation["facts"][0]["current_observed_days"], 1)

    def test_food_piece_units_and_water_legacy_magnitude_survive_summary_and_detail(self):
        for name, quantity in (("작은 간식", 2), ("큰 간식", 3)):
            self.create("treat", self.end, {"food_name": name, "unit": "piece", "quantity": quantity})
        data = self.stats("treat", start=self.end, end=self.end).json()["data"]
        offered = {m["label"]: m["value"] for m in data["metrics"] if m["label"].startswith("급여량 합계")}
        self.assertEqual(offered, {"급여량 합계 · 작은 간식": 2, "급여량 합계 · 큰 간식": 3})
        self.create("drink", self.end, {"amount": .5, "unit": "l"})
        self.create("drink", self.end, {"amount": 85})
        water = self.stats("drink", start=self.end, end=self.end).json()["data"]
        self.assertEqual(water["primary"]["value"], 500)
        self.assertIsNone(water["comparisons"][0]["current"]["value"])
        self.assertEqual(water["comparisons"][0]["current"]["partial_days"], 1)

    def test_sleep_reads_overlaps_without_materializing_all_prior_records(self):
        for offset in range(60, 95):
            self.create("sleep", self.end - timedelta(days=offset), {"kind": "rest", "minutes": 30})
        boundary = self.create("sleep", self.end - timedelta(days=14), {"kind": "rest", "minutes": 180}, hour=23)
        with patch.object(Activity, "from_db", wraps=Activity.from_db) as materialize:
            result = build_report(self.owner, end=self.end, module="sleep", card_only=True)
        self.assertLessEqual(materialize.call_count, 2)
        before = result["measurements"][0]["before"]
        self.assertEqual((before["total"], before["ids"]), (120, [str(boundary.pk)]))


class TimingCalculationTests(SimpleTestCase):
    def test_clock_center_matches_direct_circular_medoid_with_ties_and_duplicates(self):
        for minutes in ((0,), (0, 720), (1430, 10, 5), (15, 15, 100, 1150),
                        (1400, 200, 800, 540, 20, 1400, 1400),
                        tuple((i * 197) % 1440 for i in range(90))):
            with self.subTest(minutes=minutes):
                numbers = [Decimal(x) for x in minutes]
                pivot = min(numbers, key=lambda x: sum(abs(clock_distance(y, x)) for y in numbers))
                expected = (pivot + median([clock_distance(x, pivot) for x in numbers]) + 1440) % 1440
                self.assertEqual(clock_center(numbers), expected)
