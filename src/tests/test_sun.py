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


# Published sunrise and sunset times, local, to the minute. The second date is the sunset's when it
# isn't the sunrise's.
@pytest.mark.parametrize(
    "place, day, sunrise, sunset",
    [
        (WASHINGTON, (2026, 6, 21), (5, 43), (20, 37)),
        (WASHINGTON, (2026, 12, 21), (7, 23), (16, 50)),
        (WASHINGTON, (2026, 3, 20), (7, 12), (19, 20)),
        (LONDON, (2026, 6, 21), (4, 43), (21, 21)),
        (LONDON, (2026, 12, 21), (8, 4), (15, 53)),
        (SYDNEY, (2026, 6, 21), (7, 0), (16, 54)),
        (SYDNEY, (2026, 12, 21), (5, 41), (20, 5)),
        (QUITO, (2026, 9, 22), (6, 3), (18, 10)),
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
