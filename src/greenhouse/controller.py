"""Fan decision rules.

``decide`` is a pure function: it gets the time, settings, latest reading, persisted controller state
and any manual override, and returns what the fans should be doing and why. It never talks to a
sensor, a database or IFTTT, so every rule can be table-tested.

Rules, in precedence order:

1. Temperature demand (hysteresis):
   a. Temperature control switched off: off.
   b. Outside active hours: off. Temperature control is off at night, even if the reading is stale.
      Each end of the active hours is a fixed local time or a sun event (see ``active_window``).
   c. Inside active hours with no fresh reading: frozen at its previous value.
   d. Inside active hours with a fresh reading: on above ``high_f``, off below ``low_f``, otherwise
      unchanged.
2. Cycle demand: on during the scheduled cycle window, around the clock, with or without a reading,
   unless cycles are switched off.
3. Desired state:
   a. An unexpired manual override wins.
   b. With temperature control on, before the first fresh reading ever (not yet baselined), send
      nothing. With it off there's no temperature demand to guess, so cycles run without a reading.
   c. Otherwise, cycle demand OR temperature demand.

The season switch (all control off) isn't a rule here: the worker doesn't call ``decide`` at all while
the season is paused.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from zoneinfo import ZoneInfo

from greenhouse import sun
from greenhouse.models import Reading

# Readings stamped this far in the future are treated as clock skew, not as fresh data.
MAX_CLOCK_SKEW = timedelta(minutes=2)

# Sources for the two ends of the active hours.
FIXED = "fixed"
SUNRISE = sun.SUNRISE
SUNSET = sun.SUNSET

# sun.daylight, or a stand-in for tests: (start, end, latitude, longitude) -> sun.Daylight.
DaylightFn = Callable[[datetime, datetime, float, float], sun.Daylight]


@dataclass(frozen=True)
class Settings:
    high_f: float = 100.0
    low_f: float = 90.0
    timezone: str = "America/New_York"
    # With a sun source these two are the fallback for a day the sun event doesn't happen.
    active_start: time = time(6, 0)
    # Exclusive: with the default, 22:59 is the last active minute.
    active_end: time = time(23, 0)
    # What each end of the active hours follows: FIXED (the time above), or SUNRISE for the start and
    # SUNSET for the end. Documents saved before these existed load as FIXED.
    active_start_source: str = FIXED
    active_end_source: str = FIXED
    # The greenhouse, in decimal degrees (north and east positive). Needed for a sun source.
    latitude: float | None = None
    longitude: float | None = None
    cycle_interval_minutes: int = 60
    cycle_offset_minutes: int = 5
    cycle_duration_minutes: int = 2
    stale_after: timedelta = timedelta(minutes=20)
    # Owned by the dashboard switches, not the settings form.
    cycles_enabled: bool = True
    temperature_control_enabled: bool = True

    def __post_init__(self):
        if not self.low_f < self.high_f:
            raise ValueError("low_f must be below high_f")
        if self.active_start == self.active_end:
            raise ValueError("active hours must not be empty")
        if self.active_start_source not in (FIXED, SUNRISE):
            raise ValueError("active hours must start at a fixed time or at sunrise")
        if self.active_end_source not in (FIXED, SUNSET):
            raise ValueError("active hours must end at a fixed time or at sunset")
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("set both latitude and longitude, or neither")
        if self.latitude is not None:
            for name, value, limit in (("latitude", self.latitude, 90), ("longitude", self.longitude, 180)):
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError(f"{name} must be a number")
                if not -limit <= value <= limit:
                    raise ValueError(f"{name} must be between -{limit} and {limit}")
        elif self.uses_sun:
            raise ValueError("sunrise and sunset need the greenhouse latitude and longitude")
        if self.cycle_interval_minutes <= 0 or 1440 % self.cycle_interval_minutes:
            raise ValueError("cycle_interval_minutes must evenly divide a day")
        if not 0 <= self.cycle_offset_minutes < self.cycle_interval_minutes:
            raise ValueError("cycle_offset_minutes must be within the interval")
        if not 0 <= self.cycle_duration_minutes < self.cycle_interval_minutes:
            raise ValueError("cycle_duration_minutes must be shorter than the interval")
        if self.stale_after <= timedelta(0):
            raise ValueError("stale_after must be positive")
        ZoneInfo(self.timezone)  # raises for an unknown zone

    @property
    def uses_sun(self) -> bool:
        return self.active_start_source != FIXED or self.active_end_source != FIXED


@dataclass(frozen=True)
class ControllerState:
    """Persisted between ticks."""

    temp_demand: bool = False
    baselined: bool = False


@dataclass(frozen=True)
class Override:
    on: bool
    expires_at: datetime


class Reason(str, Enum):
    OVERRIDE = "manual override"
    NOT_BASELINED = "waiting for the first fresh reading"
    CYCLE = "scheduled cycle"
    TOO_HOT = "above the high threshold"
    HOLDING = "between thresholds, holding"
    COOL = "below the low threshold"
    NIGHT = "outside active hours"
    STALE = "no fresh reading, temperature demand frozen"
    TEMP_OFF = "temperature control off"


@dataclass(frozen=True)
class ActiveWindow:
    """The active hours a decision used, as dated instants in the settings' time zone.

    A source is the one actually used: FIXED with a note when a sun event didn't happen that day.
    """

    start: datetime
    end: datetime
    start_source: str
    end_source: str
    notes: tuple[str, ...] = ()
    # The two ends came out equal, so there are no active hours in this window.
    empty: bool = False
    # Two fixed times: the decision compares wall-clock times, so ``start`` and ``end`` are the
    # configured times on their dates as written, even one a clock change skips or repeats.
    wall_clock: bool = False

    def contains(self, now: datetime) -> bool:
        # In UTC: comparing two datetimes in the same ZoneInfo ignores which repeat of an hour each is.
        return not self.empty and _utc(self.start) <= _utc(now) < _utc(self.end)


@dataclass(frozen=True)
class Decision:
    # None means "send nothing": the controller has no basis for a command yet.
    desired_on: bool | None
    reason: Reason
    state: ControllerState
    sensor_fresh: bool
    in_active_hours: bool
    in_cycle: bool
    window: ActiveWindow | None = None


def is_fresh(reading: Reading | None, now: datetime, stale_after: timedelta) -> bool:
    if reading is None:
        return False
    age = now - reading.observed_at
    return -MAX_CLOCK_SKEW <= age <= stale_after


def in_active_hours(local: datetime, settings: Settings) -> bool:
    t = local.time()
    start, end = settings.active_start, settings.active_end
    if start < end:
        return start <= t < end
    # The window wraps past midnight, e.g. 20:00-04:00.
    return t >= start or t < end


def _utc(when: datetime) -> datetime:
    return when.astimezone(timezone.utc)


def _round_to_minute(when: datetime) -> datetime:
    when = _utc(when) + timedelta(seconds=30)
    return when.replace(second=0, microsecond=0)


def _sun_events(day: date, kind: str, settings: Settings, zone: ZoneInfo, daylight: DaylightFn):
    """(the sunrises or sunsets on local date ``day`` in order, None), or ([], why there are none).

    Each is rounded to the nearest minute, as almanacs publish it. A date can have two, around the
    start or end of polar day.
    """
    midnight = datetime.combine(day, time(0), tzinfo=zone)
    next_midnight = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone)
    margin = timedelta(minutes=1)  # an event seconds outside the date can round into it
    try:
        result = daylight(_utc(midnight) - margin, _utc(next_midnight) + margin, settings.latitude, settings.longitude)
        found = []
        for instant, event in result.events:
            rounded = _round_to_minute(instant)
            if event == kind and rounded.astimezone(zone).date() == day and rounded not in found:
                found.append(rounded)
    except (ArithmeticError, ValueError, TypeError) as exc:
        return [], f"{kind} couldn't be calculated ({type(exc).__name__})"
    if found:
        return found, None
    on = f"{day:%b} {day.day}"
    if result.events:
        return [], f"there is no {kind} on {on} at this location"
    if result.up_at_start:
        return [], f"the sun doesn't set on {on} at this latitude"
    return [], f"the sun doesn't rise on {on} at this latitude"


def _boundary(
    day: date,
    source: str,
    fallback: time,
    settings: Settings,
    zone: ZoneInfo,
    daylight: DaylightFn,
    not_before: datetime | None = None,
):
    """(UTC instant, source used, note) for one end of the active hours on a local date.

    A fixed time is its first occurrence that day; one skipped by a clock change moves forward by the
    gap. A sun event is the first one that day, or the first at or after ``not_before`` if there is
    one. A sun event that doesn't happen that day gives way to the fallback time, with a note.
    """
    note = None
    if source != FIXED:
        events, why = _sun_events(day, source, settings, zone, daylight)
        if events:
            later = [event for event in events if not_before is None or event >= not_before]
            return (later or events)[0], source, None
        note = f"No {source}: {why}. Using the fallback time {fallback:%H:%M}."
    return _utc(datetime.combine(day, fallback, tzinfo=zone)), FIXED, note


def _window_starting(day: date, settings: Settings, zone: ZoneInfo, daylight: DaylightFn) -> ActiveWindow:
    """The active hours that start on local date ``day``.

    The stop is that day's, at or after the start. If the day's stop is earlier than the start, the
    window runs overnight to the *next* day's stop. Only the start day's own two ends decide that.
    """
    start, start_source, start_note = _boundary(
        day, settings.active_start_source, settings.active_start, settings, zone, daylight
    )
    end, end_source, end_note = _boundary(
        day, settings.active_end_source, settings.active_end, settings, zone, daylight, not_before=start
    )
    notes = [n for n in (start_note, end_note) if n]
    empty = end == start
    if empty:
        on = f"{day:%b} {day.day}"
        notes.append(f"The active hours start and end at the same minute on {on}, so there are none.")
    elif end < start:
        # A fallback today can be what made the window run overnight, so today's note stays.
        end, end_source, next_note = _boundary(
            day + timedelta(days=1), settings.active_end_source, settings.active_end, settings, zone, daylight
        )
        if end_note:
            notes.append("So the active hours run overnight to the next day's stop.")
        if next_note:
            notes.append(next_note)
    return ActiveWindow(
        start=start.astimezone(zone),
        end=end.astimezone(zone),
        start_source=start_source,
        end_source=end_source,
        notes=tuple(notes),
        empty=empty,
    )


def active_window(
    now: datetime, settings: Settings, daylight: DaylightFn | None = None
) -> tuple[ActiveWindow, bool]:
    """(the window to report, whether ``now`` is inside the active hours).

    The window is the one containing ``now`` (today's, if yesterday's also does), otherwise the one
    that starts today.

    With two fixed times the answer comes from ``in_active_hours``, on wall-clock time as it always
    has, and the window reports the configured times as written. With a sun source the active hours are dated instants:
    ``now`` is active when it's inside the window that started today or the one that started
    yesterday (a window ends by the day after it starts). Start inclusive, end exclusive.
    """
    zone = ZoneInfo(settings.timezone)
    local = now.astimezone(zone)
    if not settings.uses_sun:
        day = local.date()
        # Overnight hours before today's stop belong to the window that began yesterday.
        if settings.active_start > settings.active_end and local.time() < settings.active_end:
            day -= timedelta(days=1)
        return window_starting(day, settings), in_active_hours(local, settings)
    today = window_starting(local.date(), settings, daylight)
    yesterday = window_starting(local.date() - timedelta(days=1), settings, daylight)
    window = yesterday if yesterday.contains(now) and not today.contains(now) else today
    return window, today.contains(now) or yesterday.contains(now)


def window_starting(day: date, settings: Settings, daylight: DaylightFn | None = None) -> ActiveWindow:
    """The active hours that start on local date ``day``."""
    zone = ZoneInfo(settings.timezone)
    if settings.uses_sun:
        return _window_starting(day, settings, zone, daylight or sun.daylight)
    overnight = settings.active_start > settings.active_end
    return ActiveWindow(
        start=datetime.combine(day, settings.active_start, tzinfo=zone),
        end=datetime.combine(day + timedelta(days=overnight), settings.active_end, tzinfo=zone),
        start_source=FIXED,
        end_source=FIXED,
        wall_clock=True,
    )


def next_cycle_start(now: datetime, settings: Settings) -> datetime | None:
    """The next minute after ``now`` at which a cycle begins, or None when cycles are off.

    Steps through real minutes rather than adding to local time, so a repeated or skipped hour at a
    daylight-saving change gives the cycle that actually runs next.
    """
    if not settings.cycles_enabled or settings.cycle_duration_minutes == 0:
        return None
    zone = ZoneInfo(settings.timezone)
    t = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    for _ in range(settings.cycle_interval_minutes + 61):  # one interval, plus a DST hour
        t += timedelta(minutes=1)
        local = t.astimezone(zone)
        minute_of_day = local.hour * 60 + local.minute
        if (minute_of_day - settings.cycle_offset_minutes) % settings.cycle_interval_minutes == 0:
            return t.astimezone(now.tzinfo)
    return None


def in_cycle(local: datetime, settings: Settings) -> bool:
    minute_of_day = local.hour * 60 + local.minute
    into_interval = (minute_of_day - settings.cycle_offset_minutes) % settings.cycle_interval_minutes
    return into_interval < settings.cycle_duration_minutes


def decide(
    now: datetime,
    settings: Settings,
    reading: Reading | None,
    state: ControllerState,
    override: Override | None = None,
    daylight: DaylightFn | None = None,
) -> Decision:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(ZoneInfo(settings.timezone))
    fresh = is_fresh(reading, now, settings.stale_after)
    window, active = active_window(now, settings, daylight)
    cycling = settings.cycles_enabled and in_cycle(local, settings)
    temperature_on = settings.temperature_control_enabled

    if not temperature_on:
        temp_demand, temp_reason = False, Reason.TEMP_OFF
    elif not active:
        temp_demand, temp_reason = False, Reason.NIGHT
    elif not fresh:
        temp_demand, temp_reason = state.temp_demand, Reason.STALE
    elif reading.temperature_f > settings.high_f:
        temp_demand, temp_reason = True, Reason.TOO_HOT
    elif reading.temperature_f < settings.low_f:
        temp_demand, temp_reason = False, Reason.COOL
    else:
        temp_demand, temp_reason = state.temp_demand, Reason.HOLDING

    new_state = replace(state, temp_demand=temp_demand, baselined=state.baselined or fresh)

    if override is not None and override.expires_at > now:
        desired, reason = override.on, Reason.OVERRIDE
    elif temperature_on and not new_state.baselined:
        desired, reason = None, Reason.NOT_BASELINED
    elif temp_demand:
        desired, reason = True, temp_reason
    elif cycling:
        desired, reason = True, Reason.CYCLE
    else:
        desired, reason = False, temp_reason

    return Decision(
        desired_on=desired,
        reason=reason,
        state=new_state,
        sensor_fresh=fresh,
        in_active_hours=active,
        in_cycle=cycling,
        window=window,
    )
