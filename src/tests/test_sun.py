from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from greenhouse import sun
from greenhouse.sun import SUNRISE, SUNSET, daylight

WASHINGTON = (38.9072, -77.0369, "America/New_York")
LONDON = (51.5074, -0.1278, "Europe/London")
SYDNEY = (-33.8688, 151.2093, "Australia/Sydney")
QUITO = (-0.1807, -78.4678, "America/Guayaquil")
LONGYEARBYEN = (78.2232, 15.6267, "Arctic/Longyearbyen")
TROMSO = (69.6492, 18.9553, "Europe/Oslo")
UTC = timezone.utc
TOLERANCE = timedelta(minutes=2)
# Around the start and end of polar day the sun skims the horizon at midnight, so a small error in
# its height moves the crossing by minutes. These events are held to four minutes, not two.
GRAZING_TOLERANCE = timedelta(minutes=4)


def local_day(place, day):
    """The events of a local calendar date, as [(local datetime, kind)]."""
    latitude, longitude, zone = place
    zone = ZoneInfo(zone)
    start = datetime(*day, tzinfo=zone)
    result = daylight(start, start + timedelta(days=1), latitude, longitude)
    return [(instant.astimezone(zone), kind) for instant, kind in result.events], result.up_at_start


def assert_events(place, day, expected, tolerance):
    events, _ = local_day(place, day)
    zone = ZoneInfo(place[2])
    assert [kind for _, kind in events] == [kind for kind, _, _ in expected]
    for (when, _), (_, hour, minute) in zip(events, expected):
        assert abs(when - datetime(*day, hour, minute, tzinfo=zone)) <= tolerance


# Sunrise and sunset as published in timeanddate.com's monthly tables, local time to the minute:
# https://www.timeanddate.com/sun/<place>?month=<m>&year=2026 with place usa/washington-dc,
# uk/london, australia/sydney or ecuador/quito. Read on 2026-12-13.
@pytest.mark.parametrize(
    "place, day, sunrise, sunset",
    [
        (WASHINGTON, (2026, 6, 21), (5, 43), (20, 36)),
        (WASHINGTON, (2026, 12, 21), (7, 23), (16, 49)),
        (WASHINGTON, (2026, 3, 20), (7, 11), (19, 20)),
        (LONDON, (2026, 6, 21), (4, 43), (21, 21)),
        (LONDON, (2026, 12, 21), (8, 3), (15, 53)),
        (SYDNEY, (2026, 6, 21), (6, 59), (16, 53)),
        (SYDNEY, (2026, 12, 21), (5, 40), (20, 5)),
        (QUITO, (2026, 9, 22), (6, 3), (18, 9)),
    ],
)
def test_matches_published_times(place, day, sunrise, sunset):
    assert_events(place, day, [(SUNRISE, *sunrise), (SUNSET, *sunset)], TOLERANCE)


# Tromsø, from https://www.timeanddate.com/sun/norway/tromso?month=<5 or 7>&year=2026 (read
# 2026-12-13). Polar day runs from May 19 through July 25; the days either side have a sunset and a
# sunrise minutes apart around midnight, and July 27 has two sunsets.
@pytest.mark.parametrize(
    "day, expected",
    [
        ((2026, 5, 15), [(SUNRISE, 1, 43), (SUNSET, 23, 48)]),
        ((2026, 5, 16), [(SUNRISE, 1, 32)]),
        ((2026, 5, 17), [(SUNSET, 0, 2), (SUNRISE, 1, 17)]),
        ((2026, 5, 18), [(SUNSET, 0, 27), (SUNRISE, 0, 52)]),
        ((2026, 5, 19), []),
        ((2026, 7, 25), []),
        ((2026, 7, 26), [(SUNSET, 0, 36), (SUNRISE, 1, 6)]),
        ((2026, 7, 27), [(SUNSET, 0, 12), (SUNRISE, 1, 29), (SUNSET, 23, 58)]),
        ((2026, 7, 28), [(SUNRISE, 1, 43), (SUNSET, 23, 47)]),
    ],
)
def test_matches_published_times_as_polar_day_starts_and_ends(day, expected):
    assert_events(TROMSO, day, expected, GRAZING_TOLERANCE)


@pytest.mark.parametrize("day, up", [((2026, 6, 21), True), ((2026, 12, 21), False)])
def test_polar_day_and_night_have_no_events(day, up):
    assert local_day(LONGYEARBYEN, day) == ([], up)
    assert local_day(TROMSO, (2026, 5, 19)) == ([], True)


def test_southern_polar_seasons_are_reversed():
    mcmurdo = (-77.85, 166.67, "Antarctica/McMurdo")
    assert local_day(mcmurdo, (2026, 12, 21)) == ([], True)
    assert local_day(mcmurdo, (2026, 6, 21)) == ([], False)


def test_events_are_utc_in_order_and_inside_the_span():
    start, end = datetime(2026, 7, 14, 0, 0, tzinfo=UTC), datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
    result = daylight(start, end, *WASHINGTON[:2])
    assert [kind for _, kind in result.events] == [SUNSET, SUNRISE, SUNSET, SUNRISE, SUNSET, SUNRISE]
    instants = [instant for instant, _ in result.events]
    assert instants == sorted(instants) and all(start <= i < end for i in instants)
    assert all(i.utcoffset() == timedelta(0) for i in instants)
    assert result.up_at_start is True  # 20:00 the evening before in Washington


def test_the_span_can_be_given_in_any_zone():
    zone = ZoneInfo("America/New_York")
    start = datetime(2026, 7, 15, tzinfo=zone)
    assert daylight(start, start + timedelta(days=1), *WASHINGTON[:2]) == daylight(
        start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC), *WASHINGTON[:2])


@pytest.mark.parametrize("cut_minutes", [1, 90, 577, 1234, 2000])
def test_adjacent_spans_share_no_event_and_lose_none(cut_minutes):
    start, end = datetime(2026, 7, 14, 0, 0, tzinfo=UTC), datetime(2026, 7, 16, 0, 0, tzinfo=UTC)
    cut = start + timedelta(minutes=cut_minutes)
    whole = daylight(start, end, *WASHINGTON[:2]).events
    parts = daylight(start, cut, *WASHINGTON[:2]).events + daylight(cut, end, *WASHINGTON[:2]).events
    assert [kind for _, kind in parts] == [kind for _, kind in whole]
    assert all(abs(a - b) <= timedelta(seconds=2) for (a, _), (b, _) in zip(parts, whole))


@pytest.mark.parametrize(
    "up_between, expected",
    [
        ((13, 14), [(13, SUNRISE), (14, SUNSET)]),  # a sunrise after noon
        ((2, 11), [(2, SUNRISE), (11, SUNSET)]),    # a sunset before noon
        ((0, 11), [(11, SUNSET)]),
        ((23, 24), [(23, SUNRISE)]),
    ],
)
def test_events_are_classed_by_direction_not_by_the_time_of_day(monkeypatch, up_between, expected):
    first, last = up_between

    def is_up(when, latitude, longitude):
        return first <= when.hour + when.minute / 60 + when.second / 3600 < last

    monkeypatch.setattr(sun, "_is_up", is_up)
    start = datetime(2026, 7, 15, tzinfo=UTC)
    result = daylight(start, start + timedelta(days=1), 0, 0)
    assert [(round((i - start).total_seconds() / 3600), kind) for i, kind in result.events] == expected


@pytest.mark.parametrize("latitude", [90, -90])
def test_the_poles_do_not_divide_by_zero(latitude):
    start = datetime(2026, 6, 21, tzinfo=UTC)
    assert daylight(start, start + timedelta(days=1), latitude, 0).events == ()


@pytest.mark.parametrize(
    "latitude, longitude", [(91, 0), (-91, 0), (0, 181), (0, -181), (float("nan"), 0), (0, float("inf"))]
)
def test_rejects_impossible_locations(latitude, longitude):
    start = datetime(2026, 6, 21, tzinfo=UTC)
    with pytest.raises(ValueError):
        daylight(start, start + timedelta(days=1), latitude, longitude)


def test_rejects_naive_times():
    with pytest.raises(ValueError):
        daylight(datetime(2026, 6, 21), datetime(2026, 6, 22), 0, 0)
