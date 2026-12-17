"""Calendar comparison periods for the statistics screens.

The period choice keeps its old URL values (7, 30, 90):
- 7: the calendar week (Monday first) that holds the end date, against the
  previous week cut to the same weekday.
- 30: the calendar month that holds the end date, against the previous month
  cut to the same day of the month (or its last day when it is shorter).
- 90: the last 90 days against the 90 days before them.

The previous period is cut to the same length so that totals and counts are
not compared across a full period and a partly finished one. That leaves a gap
of uncompared days between the two periods for weeks and months.
"""
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta

MODES = (7, 30, 90)
WEEKDAYS = "월화수목금토일"


@dataclass(frozen=True)
class Period:
    mode: int
    start: date
    end: date
    previous_start: date
    previous_end: date
    current_name: str
    previous_name: str
    note: str

    @property
    def length(self):
        return (self.end - self.start).days + 1

    @property
    def previous_length(self):
        return (self.previous_end - self.previous_start).days + 1


def _month_start(day, back=0):
    index = day.year * 12 + day.month - 1 - back
    return date(index // 12, index % 12 + 1, 1)


def _week_name(steps):
    return "이번 주" if steps == 0 else "지난 주" if steps == 1 else f"{steps}주 전"


def _month_name(steps):
    return "이번 달" if steps == 0 else "지난 달" if steps == 1 else f"{steps}달 전"


def period(mode, end, today):
    """Return the comparison period that ends on ``end`` (normally yesterday)."""
    mode = mode if mode in MODES else 7
    if mode == 7:
        start = end - timedelta(days=end.weekday())
        previous_start = start - timedelta(days=7)
        previous_end = previous_start + (end - start)
        steps = ((today - timedelta(days=today.weekday())) - start).days // 7
        note = ("" if end.weekday() == 6 else
                f"{_week_name(steps + 1)}도 {WEEKDAYS[end.weekday()]}요일까지만 비교해요.")
        return Period(mode, start, end, previous_start, previous_end,
                      _week_name(steps), _week_name(steps + 1), note)
    if mode == 30:
        start = end.replace(day=1)
        previous_start = _month_start(end, 1)
        previous_days = monthrange(previous_start.year, previous_start.month)[1]
        previous_end = previous_start + timedelta(days=min(end.day, previous_days) - 1)
        steps = (today.year * 12 + today.month) - (end.year * 12 + end.month)
        length, previous_length = end.day, (previous_end - previous_start).days + 1
        if previous_length < previous_days:
            note = f"{_month_name(steps + 1)}도 {previous_end.day}일까지만 비교해요."
        elif previous_length != length:
            note = (f"{_month_name(steps + 1)}은 {previous_days}일까지라 두 기간의 날 수가 달라요"
                    f"({previous_length}일·{length}일). 합계보다 하루 평균을 보세요.")
        else:
            note = ""
        return Period(mode, start, end, previous_start, previous_end,
                      _month_name(steps), _month_name(steps + 1), note)
    start = end - timedelta(days=89)
    return Period(mode, start, end, start - timedelta(days=90), start - timedelta(days=1),
                  "최근 90일", "그 전 90일", "")


def custom(start, end):
    """A free date range compared with the same number of days just before it."""
    length = (end - start).days + 1
    return Period(0, start, end, start - timedelta(days=length), start - timedelta(days=1),
                  "선택한 기간", "그 전 같은 기간", "")


def previous_cutoff(window, local_now):
    """Match a live calendar comparison to the room's local time of day."""
    if not window.mode or window.end != local_now.date() or window.previous_length < window.length:
        return None
    return local_now.replace(year=window.previous_end.year, month=window.previous_end.month,
                             day=window.previous_end.day)


def comparison_rows(rows, cutoff):
    """Keep full history for charts and balances, limit only the comparison."""
    if cutoff is None:
        return rows
    next_day = (cutoff + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return [row for row in rows if row.occurred_at >= next_day or
            (row.occurred_at <= cutoff and (not row.ended_at or row.ended_at <= cutoff))]


def from_report(report):
    """Previous bounds stored on a report, falling back to the old equal-length rule."""
    start, end = report["start"], report["end"]
    previous_start = report.get("previous_start")
    previous_end = report.get("previous_end")
    if previous_start is None or previous_end is None:
        return custom(start, end)
    return Period(report.get("mode", 0), start, end, previous_start, previous_end,
                  report.get("current_name", "이번 기간"), report.get("previous_name", "이전 기간"),
                  report.get("period_note", ""))


CHOICES = ((7, "주"), (30, "달"), (90, "90일"))



def enough_days(recorded, length):
    """A change is stated only when a period has records on at least two days
    and on at least half of its days. One record in a week is not a trend."""
    return recorded >= max(2, -(-length // 2))


def with_and(name):
    """Attach 와/과 to a period name: 지난 주와, 지난 달과, 그 전 90일과."""
    last = name[-1:] if name else ""
    has_final = "가" <= last <= "힣" and (ord(last) - 0xAC00) % 28
    return name + ("과" if has_final or last.isdigit() else "와")
