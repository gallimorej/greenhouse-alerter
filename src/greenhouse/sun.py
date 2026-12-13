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
from datetime import date, datetime, timedelta, timezone

ZENITH_DEGREES = 90.833
# The hour angle is undefined at the poles themselves (cos(latitude) is 0).
MAX_LATITUDE = 89.99

# How finely the day is searched for the sun crossing the horizon. A dip below it shorter than this
# (minutes after the start of polar day) can be missed.
SEARCH_STEP = timedelta(minutes=3)
SEARCH_STEPS = 12 * 60 // 3

NORMAL = "normal"
POLAR_DAY = "polar_day"
POLAR_NIGHT = "polar_night"


@dataclass(frozen=True)
class SunTimes:
    """UTC instants; None when the event doesn't happen around that solar noon."""

    sunrise: datetime | None
    sunset: datetime | None
    # NORMAL when both happen. Otherwise POLAR_DAY (the sun is up at noon) or POLAR_NIGHT, even if
    # one of the two events still happens on a day the season is changing.
    condition: str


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


def _crossing(below: datetime, above: datetime, latitude: float, longitude: float) -> datetime:
    """The instant between a moment the sun is down and a moment it's up, to the second."""
    while abs(above - below) > timedelta(seconds=1):
        middle = below + (above - below) / 2
        if _is_up(middle, latitude, longitude):
            above = middle
        else:
            below = middle
    return above


def sun_times(day: date, latitude: float, longitude: float) -> SunTimes:
    """The last sunrise in the 12 hours before, and the first sunset in the 12 hours after, solar
    noon at this longitude on UTC date ``day``.

    ``day`` is a UTC calendar date. Solar noon for it is near 12:00 UTC minus four minutes per degree
    of east longitude, so it and the events around it can fall on the neighboring UTC date, and on
    another local date again once converted to a time zone. A caller that wants the events of a local
    date looks through the neighboring calculation dates (see ``controller``).

    The events are found by following the sun's elevation through the day, not from its position at
    noon alone. Near the start or end of polar day the sun can dip below the horizon around midnight
    and rise again although its noon position says it never sets; those crossings are real events.
    """
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        raise ValueError("latitude and longitude must be finite")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("latitude or longitude out of range")
    latitude = max(-MAX_LATITUDE, min(MAX_LATITUDE, latitude))
    midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    equation_of_time, _ = _solar(midnight + timedelta(minutes=720 - 4 * longitude))
    noon = midnight + timedelta(minutes=720 - 4 * longitude - equation_of_time)

    def up(when: datetime) -> bool:
        return _is_up(when, latitude, longitude)

    def first_change(direction: int) -> datetime | None:
        """Walking away from noon, the first step from up (nearer noon) to down (farther)."""
        near, near_up = noon, up(noon)
        # One step past 12 hours, so consecutive dates' searches overlap instead of leaving a gap.
        for _ in range(SEARCH_STEPS + 1):
            far = near + direction * SEARCH_STEP
            far_up = up(far)
            if near_up and not far_up:
                return _crossing(far, near, latitude, longitude)
            near, near_up = far, far_up
        return None

    sunrise, sunset = first_change(-1), first_change(1)
    if sunrise is not None and sunset is not None:
        condition = NORMAL
    else:
        condition = POLAR_DAY if up(noon) else POLAR_NIGHT
    return SunTimes(sunrise, sunset, condition)
