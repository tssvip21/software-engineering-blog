"""Small differences read as similar; only differences past each unit's limit are changes."""
from django.test import SimpleTestCase

from care.reporting.change import clock_direction, direction


class ChangeLimitTests(SimpleTestCase):
    def test_weight_uses_two_percent_of_the_earlier_value(self):
        self.assertEqual(direction(3.22, 3.24, "kg"), "unchanged")      # 0.6%
        self.assertEqual(direction(5, 5.4, "kg"), "increase")           # 8%
        self.assertEqual(direction(0.089, 0.0904, "kg"), "unchanged")   # 89g bird, 1.6%
        self.assertEqual(direction(0.089, 0.092, "kg"), "increase")     # 3.4%
        self.assertEqual(direction(4.18, 4.08, "kg"), "decrease")       # 2.4%

    def test_amounts_times_and_counts_use_ten_percent(self):
        self.assertEqual(direction(76, 76.7, "분"), "unchanged")
        self.assertEqual(direction(77.7, 91, "분"), "increase")
        self.assertEqual(direction(14, 13, "g"), "unchanged")           # 1g of 14g is 7%, under 10%
        self.assertEqual(direction(14, 12, "g"), "decrease")            # 14%
        self.assertEqual(direction(0, 5, "g"), "increase")              # anything after nothing is a change
        self.assertEqual(direction(1.3, 1.6, "회"), "increase")

    def test_percent_values_use_ten_points_and_clock_twenty_minutes(self):
        self.assertEqual(direction(0, 9, "%"), "unchanged")
        self.assertEqual(direction(0, 10, "%"), "increase")
        self.assertEqual(direction(25, 26, "°C"), "increase")
        self.assertEqual(direction(25.2, 25.9, "°C"), "unchanged")
        self.assertEqual(clock_direction(19), "unchanged")
        self.assertEqual(clock_direction(20), "later")
        self.assertEqual(clock_direction(-25), "earlier")

    def test_missing_side_is_insufficient_and_equal_is_unchanged(self):
        self.assertEqual(direction(None, 3, "kg"), "insufficient")
        self.assertEqual(direction(3, None, "분"), "insufficient")
        self.assertEqual(direction(0, 0, "g"), "unchanged")
