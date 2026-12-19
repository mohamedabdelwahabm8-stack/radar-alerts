"""US equity market calendar without a data dependency.

Holidays follow the NYSE rule set: fixed-date holidays roll to the nearest
weekday, and the 1pm early closes on the day before Independence Day and on
Christmas Eve are flagged. This only decides *when the scanner bothers to
poll*; a wrong answer costs an idle poll, never a bad signal, because a signal
always requires a completed 5-minute bar from the feed itself.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
OPEN_TIME = time(9, 30)
CLOSE_TIME = time(16, 0)
EARLY_CLOSE = time(13, 0)
LATE_SESSION_HOURS = 4      # on an early close the late session runs 13:00-17:00


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    shift = (weekday - d.weekday()) % 7
    return d + timedelta(days=shift + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _easter(year: int) -> date:
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def holidays(year: int) -> set[date]:
    out = {
        _observed(date(year, 1, 1)),
        _nth_weekday(year, 1, 0, 3),
        _nth_weekday(year, 2, 0, 3),
        _easter(year) - timedelta(days=2),
        _last_weekday(year, 5, 0),
        _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),
        _nth_weekday(year, 11, 3, 4),
        _observed(date(year, 12, 25)),
    }
    return {d for d in out}


def early_closes(year: int) -> set[date]:
    """1pm closes: the Friday after Thanksgiving, July 3 and Christmas Eve."""
    out = {_nth_weekday(year, 11, 3, 4) + timedelta(days=1)}
    for day in (date(year, 7, 3), date(year, 12, 24)):
        if day.weekday() < 5 and day not in holidays(year):
            out.add(day)
    return out


def session_bounds(day: date) -> tuple[datetime, datetime] | None:
    if day.weekday() >= 5 or day in holidays(day.year):
        return None
    close = EARLY_CLOSE if day in early_closes(day.year) else CLOSE_TIME
    return (
        datetime.combine(day, OPEN_TIME, NY),
        datetime.combine(day, close, NY),
    )


DEFAULT_WINDOWS = [
    {"name": "premarket", "start": "04:00", "end": "09:30"},
    {"name": "regular", "start": "09:30", "end": "16:00"},
    {"name": "afterhours", "start": "16:00", "end": "20:00"},
]


def _hm(value: str) -> time:
    hour, minute = str(value).split(":")[:2]
    return time(int(hour), int(minute))


def active_window(now: datetime | None = None, windows: list[dict] | None = None) -> str | None:
    """Name of the session window that contains `now` (ET), or None.

    Windows are wall-clock times on a US trading day, so 04:00-20:00 ET covers
    the Egyptian evening and night. A holiday or a weekend closes all of them.
    """
    now = (now or datetime.now(NY)).astimezone(NY)
    bounds = session_bounds(now.date())
    if bounds is None:
        return None
    # an early close (Christmas Eve, the day after Thanksgiving) moves the
    # regular close to 13:00 and the late session to 13:00-17:00; the fixed
    # 16:00/20:00 wall clock would keep the bot polling a closed market
    early = bounds[1].time() < CLOSE_TIME
    late_end = None
    if early:
        late_end = (datetime.combine(now.date(), bounds[1].time(), NY)
                    + timedelta(hours=LATE_SESSION_HOURS)).time()
    for window in windows or DEFAULT_WINDOWS:
        start_t = _hm(window["start"])
        end_t = _hm(window["end"])
        if early:
            name = window.get("name")
            if name == "regular":
                end_t = bounds[1].time()
            elif name == "afterhours":
                start_t = bounds[1].time()
                end_t = late_end
        start = datetime.combine(now.date(), start_t, NY)
        end = datetime.combine(now.date(), end_t, NY)
        if start <= now < end:
            return window.get("name") or f"{window['start']}-{window['end']}"
    return None


def market_is_open(now: datetime | None = None, windows: list[dict] | None = None) -> bool:
    return active_window(now, windows) is not None


def next_open(now: datetime | None = None) -> datetime:
    now = (now or datetime.now(NY)).astimezone(NY)
    day = now.date()
    for _ in range(10):
        bounds = session_bounds(day)
        if bounds and bounds[0] > now:
            return bounds[0]
        if bounds and bounds[0] <= now < bounds[1]:
            return bounds[1]
        day += timedelta(days=1)
    return now + timedelta(days=1)
