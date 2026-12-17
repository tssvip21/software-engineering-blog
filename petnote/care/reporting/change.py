"""When a difference between two periods is stated as a change.

Recorded values carry ordinary noise: a scale reading, a meal logged a few
minutes late, a day with one walk fewer. Two values closer than these limits are
"similar", so the statistics screens do not turn that noise into advice.
"""
from decimal import Decimal

WEIGHT_SHARE = Decimal("0.02")    # 체중: 이전 값의 2%
AMOUNT_SHARE = Decimal("0.10")    # 양·시간·횟수: 이전 값의 10%
CLOCK_MINUTES = Decimal(20)       # 시각, 시각의 흔들림: 20분
PERCENT_POINTS = Decimal(10)      # 비율(%): 10%p
ABSOLUTE = {"°C": Decimal(1), "pH": Decimal("0.2")}


def tolerance(unit, before):
    """The smallest difference from ``before`` that counts as a change."""
    base = abs(Decimal(str(before)))
    if unit == "kg":
        return base * WEIGHT_SHARE
    if unit == "시각":
        return CLOCK_MINUTES
    if unit == "%":
        return PERCENT_POINTS
    if unit in ABSOLUTE:
        return ABSOLUTE[unit]
    return base * AMOUNT_SHARE


def direction(before, recent, unit=None):
    """increase / decrease / unchanged, or insufficient when a side is missing."""
    if before is None or recent is None:
        return "insufficient"
    diff = Decimal(str(recent)) - Decimal(str(before))
    if diff == 0 or abs(diff) < tolerance(unit, before):
        return "unchanged"
    return "increase" if diff > 0 else "decrease"


def clock_direction(shift):
    """later / earlier / unchanged for a shift in minutes on the clock."""
    if abs(Decimal(str(shift))) < CLOCK_MINUTES:
        return "unchanged"
    return "later" if shift > 0 else "earlier"
