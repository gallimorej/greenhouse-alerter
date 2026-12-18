"""Sunrise and sunset from latitude, longitude and date, calculated locally.

The equations are those of the NOAA Solar Calculator (https://gml.noaa.gov/grad/solcalc/calcdetails.html),
which follow Jean Meeus, *Astronomical Algorithms*. Sunrise and sunset are the moments the sun's upper
limb is on the horizon with standard atmospheric refraction (zenith 90.833°). The results are within
about a minute of published tables at mid-latitudes; terrain and unusual refraction aren't modeled. The
error grows near the polar circles: on the days polar day starts or ends, when the sun skims the
horizon at midnight, it is a few minutes.

Pure arithmetic: no network, no cache, nothing that can go stale.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ZENITH_DEGREES = 90.833
# The hour angle is undefined at the poles themselves (cos(latitude) is 0).
MAX_LATITUDE = 89.99

# How finely a span is searched for the sun crossing the horizon. A dip below it, or a peek above it,
# shorter than this can be missed: the last minutes before polar day or polar night sets in.
SEARCH_STEP = timedelta(minutes=3)

SUNRISE = "sunrise"
SUNSET = "sunset"


@dataclass(frozen=True)
class Daylight:
    """What the sun does over a span of time."""

    # Whether the sun is up at the start. With no events, that holds for the whole span: polar day
    # if True, polar night if False.
    up_at_start: bool
    # (UTC instant, SUNRISE or SUNSET), in the order they happen.
    events: tuple[tuple[datetime, str], ...]


def _solar(when: datetime) -> tuple[float, float]:
    """(equation of time in minutes, declination in radians) at a UTC instant."""
    julian_day = when.timestamp() / 86400 + 2440587.5
    t = (julian_day - 2451545.0) / 36525.0
    mean_longitude = math.radians((280.46646 + t * (36000.76983 + 0.0003032 * t)) % 360)
    mean_anomaly = math.radians(357.52911 + t * (35999.05029 - 0.0001537 * t))
    eccentricity = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    center = (
        math.sin(mean_anomaly) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2 * mean_anomaly) * (0.019993 - 0.000101 * t)
        + math.sin(3 * mean_anomaly) * 0.000289
    )
    omega = math.radians(125.04 - 1934.136 * t)
    apparent_longitude = math.radians(
        math.degrees(mean_longitude) + center - 0.00569 - 0.00478 * math.sin(omega)
    )
    mean_obliquity = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    obliquity = math.radians(mean_obliquity + 0.00256 * math.cos(omega))
    declination = math.asin(math.sin(obliquity) * math.sin(apparent_longitude))
    y = math.tan(obliquity / 2) ** 2
    equation_of_time = 4 * math.degrees(
        y * math.sin(2 * mean_longitude)
        - 2 * eccentricity * math.sin(mean_anomaly)
        + 4 * eccentricity * y * math.sin(mean_anomaly) * math.cos(2 * mean_longitude)
        - 0.5 * y * y * math.sin(4 * mean_longitude)
        - 1.25 * eccentricity * eccentricity * math.sin(2 * mean_anomaly)
    )
    return equation_of_time, declination


def _is_up(when: datetime, latitude: float, longitude: float) -> bool:
    """Whether the sun's upper limb is above the horizon at a UTC instant."""
    equation_of_time, declination = _solar(when)
    minutes = when.hour * 60 + when.minute + when.second / 60 + when.microsecond / 60e6
    hour_angle = math.radians((minutes + equation_of_time + 4 * longitude) / 4 - 180)
    lat = math.radians(latitude)
    cos_zenith = math.sin(lat) * math.sin(declination) + math.cos(lat) * math.cos(declination) * math.cos(
        hour_angle
    )
    return cos_zenith >= math.cos(math.radians(ZENITH_DEGREES))


def _crossing(before: datetime, after: datetime, latitude: float, longitude: float) -> datetime:
    """The instant, to the second, at which the sun's state changes between two moments."""
    state = _is_up(before, latitude, longitude)
    while after - before > timedelta(seconds=1):
        middle = before + (after - before) / 2
        if _is_up(middle, latitude, longitude) == state:
            before = middle
        else:
            after = middle
    return after


def daylight(start: datetime, end: datetime, latitude: float, longitude: float) -> Daylight:
    """Every sunrise and sunset from ``start`` up to, not including, ``end``, in order.

    The span is walked forward in time and each change is classed by its direction: the sun coming up
    is a sunrise, going down a sunset, whatever the hour. So the days polar day starts or ends come
    out right: a sunset and a sunrise minutes apart around midnight, or two sunsets on one date.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start and end must be timezone-aware")
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        raise ValueError("latitude and longitude must be finite")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("latitude or longitude out of range")
    latitude = max(-MAX_LATITUDE, min(MAX_LATITUDE, latitude))
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    up_at_start = _is_up(start, latitude, longitude)
    events = []
    at, up = start, up_at_start
    while at < end:
        following = min(at + SEARCH_STEP, end)
        following_up = _is_up(following, latitude, longitude)
        if following_up != up:
            change = _crossing(at, following, latitude, longitude)
            if change < end:
                events.append((change, SUNRISE if following_up else SUNSET))
        at, up = following, following_up
    return Daylight(up_at_start, tuple(events))
