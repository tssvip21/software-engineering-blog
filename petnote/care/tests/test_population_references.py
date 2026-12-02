from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from care.breeds import assessed_weight_reference, catalogue, reference_for, suggest_size, weight_range
from care.tests.test_functional import CareCase


class ReferenceTests(SimpleTestCase):
    def setUp(self):
        self.room = SimpleNamespace(species="dog", breed_key="sample", maturity="adult", sex="female", birth_date=None)

    def test_published_subgroups_control_weight_intervals(self):
        breed = {"reference": {"unit": "kg", "weights": {"female": [15, 19]}}}
        self.assertEqual(weight_range(breed, "female"), (15, 19))
        self.assertIsNone(weight_range(breed, "male"))
        self.assertIsNone(weight_range(breed))
        breed["reference"]["weights"]["male"] = [18, 23]
        self.assertEqual(weight_range(breed), (15, 23))
        breed["reference"]["weights"]["male"] = [20, 23]
        self.assertIsNone(weight_range(breed))
        breed["reference"]["weights"]["all"] = [17, 22]
        self.assertEqual(weight_range(breed), (17, 22))

    def test_cat_frame_guide_matches_registered_adult_group_only(self):
        self.room.species, self.room.breed_key = "cat", "unknown"
        for size, interval in (("small", (3, 4)), ("medium", (4, 6)), ("large", (4, 6))):
            self.room.size = size
            ref = reference_for(self.room, {"value": 4, "date": date(2026, 11, 10)})
            self.assertFalse(ref["available"])
            guide = ref["frame_guide"]
            self.assertEqual((guide["low_kg"], guide["high_kg"]), interval)
            self.assertNotIn("position", ref)
            self.assertIsNone(ref["observation"])
        for field, value in (("maturity", "growing"), ("maturity", ""), ("size", ""), ("species", "dog"),
                             ("breed_key", "cat-korean-shorthair")):
            with self.subTest(field=field, value=value), patch.object(self.room, field, value):
                self.assertIsNone(reference_for(self.room)["frame_guide"])

    def test_adult_dog_frame_band_is_a_classification_without_a_target(self):
        self.room.breed_key, self.room.size = "mixed", "medium"
        ref = reference_for(self.room, {"value": 30, "date": date(2026, 11, 12)})
        self.assertEqual(ref["frame_classification"]["band"], "10 kg 이상 25 kg 미만")
        self.assertFalse(ref["available"])
        self.assertNotIn("position", ref)
        self.assertIsNone(ref["observation"])
        for low, high, expected in ((9, 10, ""), (10, 18, "medium"), (24, 25, ""), (25, 28, "large")):
            breed = {"species": "dog", "reference": {"unit": "kg", "weights": {"all": [low, high]}}}
            self.assertEqual(suggest_size(breed), expected)
        self.room.maturity = "growing"
        self.assertIsNone(reference_for(self.room)["frame_classification"])

    def test_eligible_observation_without_range(self):
        breed = {"key": "sample", "ko": "검사용", "en": "Sample", "species": "dog", "reference": None,
                 "observation": {"statistic": "median", "value_kg": 4.1, "sex": "female"}}
        with patch("care.breeds.catalogue", return_value={"sample": breed}):
            ref = reference_for(self.room)
            self.assertFalse(ref["available"])
            self.assertEqual(ref["observation"]["statistic_label"], "중앙값")
            for field, value in (("sex", "male"), ("sex", ""), ("maturity", "growing"), ("species", "cat")):
                with self.subTest(field=field, value=value), patch.object(self.room, field, value):
                    output = reference_for(self.room)
                    self.assertIsNone(output["observation"])
                    self.assertNotIn("observation", output["breed"] or {})

    def test_real_catalogue_provenance(self):
        stats = [b["observation"] for b in catalogue().values() if b.get("observation")]
        self.assertTrue(stats)
        for obs in stats:
            with self.subTest(source=obs.get("source")):
                self.assertIn(obs["statistic"], ("mean", "median"))
                self.assertIsInstance(obs["n"], int)
                self.assertGreater(obs["n"], 0)
                self.assertGreater(obs["value_kg"], 0)
                self.assertTrue(all(obs.get(k) for k in ("source", "region", "population", "caveat", "checked")))
                self.assertTrue(obs["url"].startswith("https://"))
        for breed in catalogue().values():
            ref = breed.get("reference")
            if ref:
                self.assertTrue(ref["url"].startswith("https://"))
                self.assertTrue(ref["source"] and ref["checked"])
                self.assertTrue(all(weight_range(breed, sex) for sex in ref["weights"]), breed["key"])

    def test_clinical_estimate_requires_eligible_visit(self):
        day = date(2026, 11, 10)
        def estimate(**kwargs):
            inputs = dict(kg=Decimal("8"), score=7, assessor="vet", measured_on=day, today=day, adult_at_visit="yes")
            return assessed_weight_reference(self.room, **{**inputs, **kwargs})
        result = estimate()
        self.assertEqual((result["low"], result["high"]), (Decimal("6.6"), Decimal("7.0")))
        for field, value in (("adult_at_visit", None), ("assessor", "guardian"), ("score", 5), ("score", 9),
                             ("kg", None), ("kg", "NaN"), ("kg", -2), ("measured_on", day + timedelta(days=1))):
            with self.subTest(field=field, value=value):
                self.assertIsNone(estimate(**{field: value}))
        for field, value in (("birth_date", day + timedelta(days=1)), ("species", "bird"), ("maturity", "growing")):
            with self.subTest(field=field, value=value), patch.object(self.room, field, value):
                self.assertIsNone(estimate())


class WeightVisitInputTests(CareCase):
    def test_vet_confirmation_is_optional_and_visit_specific(self):
        self.assertNotIn("bcs_adult", self.make("weight").payload)
        self.assertEqual(self.make("weight", bcs="7", bcs_by="vet", bcs_adult="yes").payload["bcs_adult"], "yes")
        for score, assessor in (("", "vet"), ("7", "guardian")):
            form = self.form("weight", bcs=score, bcs_by=assessor, bcs_adult="yes")
            self.assertFalse(form.is_valid())
            self.assertIn("bcs_adult", form.errors)
        self.room.species = "bird"
        form = self.form("weight", bcs="7", bcs_by="vet", bcs_adult="yes")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("bcs_adult", form.cleaned_payload())
