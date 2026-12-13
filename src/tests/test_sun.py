from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from greenhouse.sun import NORMAL, POLAR_DAY, POLAR_NIGHT, sun_times

WASHINGTON = (38.9072, -77.0369, "America/New_York")
LONDON = (51.5074, -0.1278, "Europe/London")
SYDNEY = (-33.8688, 151.2093, "Australia/Sydney")
QUITO = (-0.1807, -78.4678, "America/Guayaquil")
REYKJAVIK = (64.1466, -21.9426, "Atlantic/Reykjavik")
LONGYEARBYEN = (78.2232, 15.6267, "Arctic/Longyearbyen")
TOLERANCE = timedelta(minutes=2)


TROMSO = (69.6492, 18.9553, "Europe/Oslo")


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
    latitude, longitude, zone = place
    zone = ZoneInfo(zone)
    # Sydney's events for a local date belong to the previous UTC calculation date.
    for calculation in (date(*day) - timedelta(days=1), date(*day)):
        times = sun_times(calculation, latitude, longitude)
        if times.sunrise.astimezone(zone).date() == date(*day):
            break
    assert times.condition == NORMAL
    assert abs(times.sunrise.astimezone(zone) - datetime(*day, *sunrise, tzinfo=zone)) <= TOLERANCE
    assert abs(times.sunset.astimezone(zone) - datetime(*day, *sunset, tzinfo=zone)) <= TOLERANCE


# Around the start and end of polar day the sun skims the horizon at midnight, so a small error in
# its height moves the crossing by minutes. These events are held to four minutes, not two.
GRAZING_TOLERANCE = timedelta(minutes=4)


def near(event, *local):
    zone = ZoneInfo(TROMSO[2])
    return event is not None and abs(event.astimezone(zone) - datetime(*local, tzinfo=zone)) <= GRAZING_TOLERANCE


def test_the_last_sunrise_before_polar_day_is_found():
    # Tromsø, from https://www.timeanddate.com/sun/norway/tromso?month=5&year=2026 (read 2026-12-13):
    # May 17 sunrise 01:17; May 18 sunset 00:27 then sunrise 00:52; up all day from May 19. At noon on
    # May 18 the sun's position alone says it never sets, yet it rose 25 minutes after setting.
    latitude, longitude, _ = TROMSO
    may_17 = sun_times(date(2026, 5, 17), latitude, longitude)
    assert may_17.condition == NORMAL
    assert near(may_17.sunrise, 2026, 5, 17, 1, 17) and near(may_17.sunset, 2026, 5, 18, 0, 27)
    may_18 = sun_times(date(2026, 5, 18), latitude, longitude)
    assert near(may_18.sunrise, 2026, 5, 18, 0, 52)
    assert (may_18.sunset, may_18.condition) == (None, POLAR_DAY)
    may_19 = sun_times(date(2026, 5, 19), latitude, longitude)
    assert (may_19.sunrise, may_19.sunset, may_19.condition) == (None, None, POLAR_DAY)


def test_the_first_sunset_after_polar_day_is_found():
    # Same source, month=7: up all day through July 25; July 26 sunset 00:36 then sunrise 01:06;
    # July 27 sunset 00:12, sunrise 01:29, sunset 23:58.
    latitude, longitude, _ = TROMSO
    july_24 = sun_times(date(2026, 7, 24), latitude, longitude)
    assert (july_24.sunrise, july_24.sunset, july_24.condition) == (None, None, POLAR_DAY)
    july_25 = sun_times(date(2026, 7, 25), latitude, longitude)
    assert july_25.sunrise is None and near(july_25.sunset, 2026, 7, 26, 0, 36)
    july_26 = sun_times(date(2026, 7, 26), latitude, longitude)
    assert near(july_26.sunrise, 2026, 7, 26, 1, 6) and near(july_26.sunset, 2026, 7, 27, 0, 12)
    july_27 = sun_times(date(2026, 7, 27), latitude, longitude)
    assert near(july_27.sunrise, 2026, 7, 27, 1, 29) and near(july_27.sunset, 2026, 7, 27, 23, 58)


def test_events_are_utc_and_surround_solar_noon():
    times = sun_times(date(2026, 7, 15), *WASHINGTON[:2])
    assert times.sunrise.utcoffset() == timedelta(0) and times.sunset.utcoffset() == timedelta(0)
    assert times.sunrise < datetime(2026, 7, 15, 17, 14, tzinfo=ZoneInfo("UTC")) < times.sunset


def test_a_sunset_can_fall_after_local_midnight():
    latitude, longitude, zone = REYKJAVIK
    times = sun_times(date(2026, 6, 21), latitude, longitude)
    assert times.sunset.astimezone(ZoneInfo(zone)).date() == date(2026, 6, 22)


@pytest.mark.parametrize("day, condition", [((2026, 6, 21), POLAR_DAY), ((2026, 12, 21), POLAR_NIGHT)])
def test_polar_day_and_night_have_no_events(day, condition):
    times = sun_times(date(*day), *LONGYEARBYEN[:2])
    assert (times.sunrise, times.sunset, times.condition) == (None, None, condition)


def test_southern_polar_seasons_are_reversed():
    assert sun_times(date(2026, 12, 21), -78.0, 166.0).condition == POLAR_DAY
    assert sun_times(date(2026, 6, 21), -78.0, 166.0).condition == POLAR_NIGHT


@pytest.mark.parametrize("latitude", [90, -90])
def test_the_poles_do_not_divide_by_zero(latitude):
    assert sun_times(date(2026, 6, 21), latitude, 0).condition in (POLAR_DAY, POLAR_NIGHT)


@pytest.mark.parametrize(
    "latitude, longitude", [(91, 0), (-91, 0), (0, 181), (0, -181), (float("nan"), 0), (0, float("inf"))]
)
def test_rejects_impossible_locations(latitude, longitude):
    with pytest.raises(ValueError):
        sun_times(date(2026, 6, 21), latitude, longitude)
