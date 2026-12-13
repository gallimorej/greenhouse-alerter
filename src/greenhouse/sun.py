"""Sunrise and sunset from latitude, longitude and date, calculated locally.

The equations are those of the NOAA Solar Calculator (https://gml.noaa.gov/grad/solcalc/calcdetails.html),
which follow Jean Meeus, *Astronomical Algorithms*. Sunrise and sunset are the moments the sun's upper
limb is on the horizon with standard atmospheric refraction (zenith 90.833°). The results are within
about a minute of published tables at mid-latitudes; terrain and unusual refraction aren't modeled, and
the error grows near the polar circles.

Pure arithmetic: no network, no cache, nothing that can go stale.
"""

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

ZENITH_DEGREES = 90.833
# The hour angle is undefined at the poles themselves (cos(latitude) is 0).
MAX_LATITUDE = 89.99

NORMAL = "normal"
POLAR_DAY = "polar_day"
POLAR_NIGHT = "polar_night"


@dataclass(frozen=True)
class SunTimes:
    """UTC instants; None when the event doesn't happen around that solar noon."""

    sunrise: datetime | None
    sunset: datetime | None
    condition: str  # NORMAL, POLAR_DAY (sun stays up) or POLAR_NIGHT (sun stays down)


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


def _cos_hour_angle(latitude: float, declination: float) -> float:
    lat = math.radians(latitude)
    return math.cos(math.radians(ZENITH_DEGREES)) / (math.cos(lat) * math.cos(declination)) - math.tan(
        lat
    ) * math.tan(declination)


def sun_times(day: date, latitude: float, longitude: float) -> SunTimes:
    """The sunrise before and the sunset after solar noon at this longitude on UTC date ``day``.

    ``day`` is a UTC calendar date. Solar noon for it is near 12:00 UTC minus four minutes per degree
    of east longitude, so it and the events around it can fall on the neighboring UTC date, and on
    another local date again once converted to a time zone. A caller that wants the events of a local
    date looks through the neighboring calculation dates (see ``controller``).
    """
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        raise ValueError("latitude and longitude must be finite")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("latitude or longitude out of range")
    latitude = max(-MAX_LATITUDE, min(MAX_LATITUDE, latitude))
    midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)

    def noon_minutes(equation_of_time: float) -> float:
        return 720 - 4 * longitude - equation_of_time

    equation_of_time, declination = _solar(midnight + timedelta(minutes=720 - 4 * longitude))
    noon = noon_minutes(equation_of_time)
    cos_h = _cos_hour_angle(latitude, declination)
    if cos_h > 1:
        return SunTimes(None, None, POLAR_NIGHT)
    if cos_h < -1:
        return SunTimes(None, None, POLAR_DAY)

    def event(sign: int) -> tuple[datetime | None, str]:
        minutes = noon + sign * 4 * math.degrees(math.acos(cos_h))
        # One refinement: the sun's position at the estimated event rather than at noon.
        eq, decl = _solar(midnight + timedelta(minutes=minutes))
        refined = _cos_hour_angle(latitude, decl)
        if refined > 1:
            return None, POLAR_NIGHT
        if refined < -1:
            return None, POLAR_DAY
        minutes = noon_minutes(eq) + sign * 4 * math.degrees(math.acos(refined))
        return midnight + timedelta(minutes=minutes), NORMAL

    sunrise, rise_condition = event(-1)
    sunset, set_condition = event(1)
    condition = rise_condition if rise_condition != NORMAL else set_condition
    return SunTimes(sunrise, sunset, condition)
