from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from greenhouse import sun
from greenhouse.controller import (
    FIXED,
    SUNRISE,
    SUNSET,
    ControllerState,
    Override,
    Reason,
    Settings,
    active_window,
    window_starting,
    decide,
    in_active_hours,
    in_cycle,
)
from greenhouse.models import Reading

NY = ZoneInfo("America/New_York")
SETTINGS = Settings()
BASELINED = ControllerState(temp_demand=False, baselined=True)
HOT = ControllerState(temp_demand=True, baselined=True)


def at(hour, minute, day=(2026, 7, 15)):
    return datetime(*day, hour, minute, tzinfo=NY).astimezone(timezone.utc)


def reading(now, temp, age=timedelta(minutes=1)):
    return Reading(sensor_id="s1", observed_at=now - age, temperature_f=temp)


# --- Temperature demand (hysteresis) -------------------------------------------------------------

@pytest.mark.parametrize(
    "temp, prior, expected_on, expected_reason",
    [
        (100.1, BASELINED, True, Reason.TOO_HOT),
        (100.0, BASELINED, False, Reason.HOLDING),  # exactly at high is in the band
        (100.0, HOT, True, Reason.HOLDING),
        (95.0, BASELINED, False, Reason.HOLDING),
        (95.0, HOT, True, Reason.HOLDING),
        (90.0, HOT, True, Reason.HOLDING),  # exactly at low is in the band
        (89.9, HOT, False, Reason.COOL),
    ],
)
def test_hysteresis(temp, prior, expected_on, expected_reason):
    now = at(12, 20)
    d = decide(now, SETTINGS, reading(now, temp), prior)
    assert d.desired_on is expected_on
    assert d.reason is expected_reason
    assert d.state.temp_demand is expected_on


# --- Cycle window --------------------------------------------------------------------------------

@pytest.mark.parametrize("minute, cycling", [(4, False), (5, True), (6, True), (7, False)])
def test_cycle_boundaries(minute, cycling):
    now = at(12, minute)
    d = decide(now, SETTINGS, reading(now, 80), BASELINED)
    assert d.in_cycle is cycling
    assert d.desired_on is cycling
    assert d.reason is (Reason.CYCLE if cycling else Reason.COOL)


def test_cycle_runs_at_night():
    now = at(3, 5)
    d = decide(now, SETTINGS, reading(now, 80), BASELINED)
    assert (d.desired_on, d.reason) == (True, Reason.CYCLE)


def test_cycle_ends_on_time_when_in_band():
    """Deliberate change from the old app: a cycle in the band ends at :07."""
    now = at(12, 7)
    d = decide(now, SETTINGS, reading(now, 95), BASELINED)
    assert (d.desired_on, d.reason) == (False, Reason.HOLDING)


def test_cycle_does_not_end_hot_fans():
    now = at(12, 7)
    d = decide(now, SETTINGS, reading(now, 95), HOT)
    assert d.desired_on is True


# --- Active hours --------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "hour, minute, active", [(5, 59, False), (6, 0, True), (22, 59, True), (23, 0, False)]
)
def test_active_hour_boundaries(hour, minute, active):
    now = at(hour, minute)
    d = decide(now, SETTINGS, reading(now, 101), BASELINED)
    assert d.in_active_hours is active
    assert d.desired_on is active
    assert d.reason is (Reason.TOO_HOT if active else Reason.NIGHT)


def test_night_turns_hot_fans_off_at_23():
    now = at(23, 0)
    d = decide(now, SETTINGS, reading(now, 105), HOT)
    assert (d.desired_on, d.reason) == (False, Reason.NIGHT)
    assert d.state.temp_demand is False


def test_overnight_active_window():
    s = Settings(active_start=time(20, 0), active_end=time(4, 0))
    assert in_active_hours(datetime(2026, 7, 15, 21, 0), s)
    assert in_active_hours(datetime(2026, 7, 15, 3, 59), s)
    assert not in_active_hours(datetime(2026, 7, 15, 4, 0), s)
    assert not in_active_hours(datetime(2026, 7, 15, 12, 0), s)


# --- Stale or missing readings -------------------------------------------------------------------

@pytest.mark.parametrize("prior", [BASELINED, HOT])
def test_stale_reading_freezes_temp_demand(prior):
    now = at(12, 20)
    stale = reading(now, 70, age=timedelta(minutes=21))
    d = decide(now, SETTINGS, stale, prior)
    assert d.sensor_fresh is False
    assert d.desired_on is prior.temp_demand
    assert d.reason is Reason.STALE
    assert d.state.temp_demand is prior.temp_demand


def test_reading_exactly_at_stale_limit_is_fresh():
    now = at(12, 20)
    d = decide(now, SETTINGS, reading(now, 101, age=timedelta(minutes=20)), BASELINED)
    assert d.sensor_fresh is True


def test_future_reading_beyond_skew_is_stale():
    now = at(12, 20)
    d = decide(now, SETTINGS, reading(now, 101, age=-timedelta(minutes=3)), BASELINED)
    assert d.sensor_fresh is False


def test_no_sensor_linked_freezes_and_cycles_continue():
    now = at(12, 5)
    d = decide(now, SETTINGS, None, BASELINED)
    assert (d.desired_on, d.reason) == (True, Reason.CYCLE)
    now = at(12, 10)
    d = decide(now, SETTINGS, None, BASELINED)
    assert (d.desired_on, d.reason) == (False, Reason.STALE)


def test_stale_and_hot_at_22_59_then_23_00_goes_off():
    late = at(22, 59)
    d = decide(late, SETTINGS, None, HOT)
    assert d.desired_on is True
    d = decide(at(23, 0), SETTINGS, None, d.state)
    assert (d.desired_on, d.reason) == (False, Reason.NIGHT)


def test_recovery_after_stale_resumes_from_frozen_value():
    now = at(12, 20)
    frozen = decide(now, SETTINGS, None, HOT).state
    assert frozen.temp_demand is True
    d = decide(now, SETTINGS, reading(now, 95), frozen)  # in band: keeps the frozen ON
    assert d.desired_on is True
    d = decide(now, SETTINGS, reading(now, 85), d.state)
    assert d.desired_on is False


# --- Startup baseline ----------------------------------------------------------------------------

def test_not_baselined_sends_nothing_even_during_cycle():
    now = at(12, 5)
    d = decide(now, SETTINGS, None, ControllerState())
    assert (d.desired_on, d.reason) == (None, Reason.NOT_BASELINED)
    assert d.state.baselined is False


def test_first_fresh_reading_baselines():
    now = at(12, 20)
    d = decide(now, SETTINGS, reading(now, 101), ControllerState())
    assert d.state.baselined is True
    assert d.desired_on is True


def test_fresh_reading_at_night_baselines():
    now = at(2, 20)
    d = decide(now, SETTINGS, reading(now, 70), ControllerState())
    assert d.state.baselined is True
    assert (d.desired_on, d.reason) == (False, Reason.NIGHT)


def test_baseline_survives_losing_the_sensor():
    now = at(12, 20)
    d = decide(now, SETTINGS, None, BASELINED)
    assert d.state.baselined is True
    assert d.desired_on is False


# --- Manual override -----------------------------------------------------------------------------

@pytest.mark.parametrize("on", [True, False])
def test_override_wins(on):
    now = at(12, 5)  # mid-cycle and hot
    d = decide(now, SETTINGS, reading(now, 105), HOT, Override(on, now + timedelta(hours=1)))
    assert (d.desired_on, d.reason) == (on, Reason.OVERRIDE)
    assert d.state.temp_demand is True  # hysteresis keeps tracking underneath


def test_override_before_baseline_is_honored():
    now = at(12, 20)
    d = decide(now, SETTINGS, None, ControllerState(), Override(True, now + timedelta(hours=1)))
    assert (d.desired_on, d.reason) == (True, Reason.OVERRIDE)


def test_expired_override_is_ignored():
    now = at(12, 20)
    d = decide(now, SETTINGS, reading(now, 80), BASELINED, Override(True, now))
    assert (d.desired_on, d.reason) == (False, Reason.COOL)


# --- Time zones ----------------------------------------------------------------------------------

def test_dst_spring_forward_uses_local_wall_clock():
    # 2026-03-08: clocks jump 02:00 -> 03:00 in New York. 07:00 UTC is 03:00 EDT.
    now = datetime(2026, 3, 8, 7, 5, tzinfo=timezone.utc)
    d = decide(now, SETTINGS, reading(now, 70), BASELINED)
    assert d.in_cycle is True
    assert d.in_active_hours is False


def test_dst_fall_back_both_1am_hours_cycle():
    # 2026-11-01: 01:00-02:00 happens twice in New York (05:00 and 06:00 UTC).
    for utc_hour in (5, 6):
        now = datetime(2026, 11, 1, utc_hour, 5, tzinfo=timezone.utc)
        assert now.astimezone(NY).hour == 1
        assert decide(now, SETTINGS, reading(now, 70), BASELINED).in_cycle is True


def test_naive_now_is_rejected():
    with pytest.raises(ValueError):
        decide(datetime(2026, 7, 15, 12, 0), SETTINGS, None, BASELINED)


# --- Settings validation -------------------------------------------------------------------------

@pytest.mark.parametrize(
    "kwargs",
    [
        {"high_f": 90, "low_f": 90},
        {"high_f": 80, "low_f": 90},
        {"active_start": time(6), "active_end": time(6)},
        {"cycle_interval_minutes": 7},
        {"cycle_offset_minutes": 60},
        {"cycle_duration_minutes": 60},
        {"stale_after": timedelta(0)},
        {"timezone": "Mars/Olympus_Mons"},
    ],
)
def test_invalid_settings(kwargs):
    with pytest.raises(Exception):
        Settings(**kwargs)


def test_custom_cycle_interval():
    s = Settings(cycle_interval_minutes=30, cycle_offset_minutes=10, cycle_duration_minutes=3)
    assert [m for m in range(60) if in_cycle(datetime(2026, 7, 15, 12, m), s)] == [10, 11, 12, 40, 41, 42]


# --- Sun-based active hours ----------------------------------------------------------------------

WASHINGTON = {"latitude": 38.9072, "longitude": -77.0369}
SUN = Settings(active_start_source=SUNRISE, active_end_source=SUNSET, **WASHINGTON)
UTC = timezone.utc


def local(*args, zone=NY, fold=0):
    return datetime(*args, tzinfo=zone, fold=fold)


def fake_sun(table=None, default=(time(6, 0), time(20, 0)), zone=NY, up=False):
    """A stand-in for sun.daylight. Per local date: (sunrise, sunset), each a time of day on that
    date, an instant, None, or a list of those."""
    def instants(day, value):
        values = value if isinstance(value, list) else [value]
        return [
            v if isinstance(v, datetime) else datetime.combine(day, v, tzinfo=zone).astimezone(UTC)
            for v in values if v is not None
        ]

    def daylight(start, end, latitude, longitude):
        events = []
        day = start.astimezone(zone).date() - timedelta(days=1)
        while day <= end.astimezone(zone).date() + timedelta(days=1):
            rise, set_ = (table or {}).get(day, default)
            events += [(i, SUNRISE) for i in instants(day, rise)] + [(i, SUNSET) for i in instants(day, set_)]
            day += timedelta(days=1)
        return sun.Daylight(up, tuple(sorted(e for e in events if start <= e[0] < end)))

    return daylight


def hhmm(window):
    return window.start.strftime("%m-%d %H:%M"), window.end.strftime("%m-%d %H:%M")


# On July 15, 2026 the sun rises in Washington at 05:55 and sets at 20:33 (to the nearest minute).
@pytest.mark.parametrize(
    "hour, minute, active",
    [(5, 54, False), (5, 55, True), (12, 0, True), (20, 32, True), (20, 33, False), (23, 0, False)],
)
def test_sunrise_to_sunset_boundary_minutes(hour, minute, active):
    window, is_active = active_window(at(hour, minute), SUN)
    assert is_active is active
    assert hhmm(window) == ("07-15 05:55", "07-15 20:33")
    assert (window.start_source, window.end_source, window.notes) == (SUNRISE, SUNSET, ())


def test_sunrise_to_fixed_time():
    s = replace(SUN, active_end_source=FIXED, active_end=time(22, 0))
    window, _ = active_window(at(12, 0), s)
    assert hhmm(window) == ("07-15 05:55", "07-15 22:00")
    assert (window.start_source, window.end_source) == (SUNRISE, FIXED)
    assert [active_window(at(*t), s)[1] for t in ((5, 54), (5, 55), (21, 59), (22, 0))] == [
        False, True, True, False]


def test_fixed_time_to_sunset():
    s = replace(SUN, active_start_source=FIXED, active_start=time(7, 0))
    window, _ = active_window(at(12, 0), s)
    assert hhmm(window) == ("07-15 07:00", "07-15 20:33")
    assert (window.start_source, window.end_source) == (FIXED, SUNSET)
    assert [active_window(at(*t), s)[1] for t in ((6, 59), (7, 0), (20, 32), (20, 33))] == [
        False, True, True, False]


def test_fixed_window_is_reported_with_its_dates():
    window, is_active = active_window(at(12, 0), SETTINGS)
    assert is_active and hhmm(window) == ("07-15 06:00", "07-15 23:00")
    assert (window.start_source, window.end_source, window.notes) == (FIXED, FIXED, ())
    overnight = Settings(active_start=time(20, 0), active_end=time(4, 0))
    window, is_active = active_window(at(3, 0), overnight)
    assert is_active and hhmm(window) == ("07-14 20:00", "07-15 04:00")
    window, is_active = active_window(at(12, 0), overnight)
    assert not is_active and hhmm(window) == ("07-15 20:00", "07-16 04:00")


def test_a_mixed_window_whose_ends_cross_runs_overnight_to_the_next_sunset():
    # In December the sun sets at 16:49, before an 18:00 start.
    s = replace(SUN, active_start_source=FIXED, active_start=time(18, 0))
    day = (2026, 12, 21)
    window, is_active = active_window(at(12, 0, day), s)
    assert is_active and hhmm(window) == ("12-20 18:00", "12-21 16:49")
    assert active_window(at(16, 48, day), s)[1] is True
    assert active_window(at(16, 49, day), s)[1] is False
    assert active_window(at(17, 59, day), s)[1] is False
    window, is_active = active_window(at(18, 0, day), s)
    assert is_active and hhmm(window) == ("12-21 18:00", "12-22 16:50")


def test_yesterdays_overnight_window_stays_open_when_today_no_longer_wraps():
    # Sunrise moves from after the 06:30 stop to before it.
    s = replace(SUN, active_end_source=FIXED, active_end=time(6, 30))
    rises = fake_sun({date(2026, 7, 14): (time(6, 31), None), date(2026, 7, 15): (time(6, 29), None)})

    def check(now):
        return active_window(now, s, rises)

    assert check(at(6, 30, (2026, 7, 14)))[1] is False
    assert check(at(6, 31, (2026, 7, 14)))[1] is True
    for hour, minute in ((0, 0), (3, 0), (6, 28)):  # through midnight, on yesterday's window
        window, is_active = check(at(hour, minute))
        assert is_active and hhmm(window) == ("07-14 06:31", "07-15 06:30")
    window, is_active = check(at(6, 29))  # both windows hold it; today's is reported
    assert is_active and hhmm(window) == ("07-15 06:29", "07-15 06:30")
    assert check(at(6, 30))[1] is False
    assert check(at(12, 0))[1] is False


def test_todays_window_wraps_when_yesterdays_did_not():
    s = replace(SUN, active_end_source=FIXED, active_end=time(6, 30))
    rises = fake_sun({date(2026, 7, 14): (time(6, 29), None), date(2026, 7, 15): (time(6, 31), None)})
    assert active_window(at(6, 29, (2026, 7, 14)), s, rises)[1] is True
    assert active_window(at(12, 0, (2026, 7, 14)), s, rises)[1] is False
    assert active_window(at(3, 0), s, rises)[1] is False  # yesterday's window ended yesterday
    window, is_active = active_window(at(6, 31), s, rises)
    assert is_active and hhmm(window) == ("07-15 06:31", "07-16 06:30")
    assert active_window(at(3, 0, (2026, 7, 16)), s, rises)[1] is True


def test_ends_that_round_to_the_same_minute_leave_no_active_hours():
    s = replace(SUN, active_end_source=FIXED, active_end=time(6, 30))
    rise = datetime(2026, 7, 15, 6, 29, 40, tzinfo=NY).astimezone(UTC)
    rises = fake_sun({date(2026, 7, 15): (rise, None)})
    for hour, minute in ((6, 29), (6, 30), (12, 0), (23, 59)):
        window, is_active = active_window(at(hour, minute), s, rises)
        assert not is_active and window.empty
        assert window.notes == ("The active hours start and end at the same minute on Jul 15, so there are none.",)


def test_a_fallback_equal_to_the_other_end_leaves_no_active_hours():
    # No sunrise, so the 06:00 fallback, and a sunset at 06:00 too: empty, not all day.
    sets = fake_sun(default=(None, time(6, 0)))
    for hour in (3, 6, 12):
        window, is_active = active_window(at(hour, 0), SUN, sets)
        assert not is_active and window.empty
        assert (window.start_source, window.end_source) == (FIXED, SUNSET)
        assert len(window.notes) == 2 and "Using the fallback time 06:00" in window.notes[0]


@pytest.mark.parametrize("as_local", [True, False])
def test_a_sunset_in_the_repeated_hour_ends_control_only_at_that_instant(as_local):
    # November 1, 2026: 01:00-02:00 happens twice in New York. The sunset is the second 01:30.
    s = replace(SUN, active_start_source=FIXED, active_start=time(0, 10))
    sunset = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    sets = fake_sun({date(2026, 11, 1): (None, sunset)})

    def active(utc_hour, minute):
        now = datetime(2026, 11, 1, utc_hour, minute, tzinfo=UTC)
        return active_window(now.astimezone(NY) if as_local else now, s, sets)[1]

    assert active(5, 30) is True   # the first 01:30
    assert active(5, 59) is True
    assert active(6, 29) is True   # the second 01:29
    assert active(6, 30) is False  # the second 01:30
    assert local(2026, 11, 1, 1, 30) == local(2026, 11, 1, 1, 30, fold=1)  # why UTC is compared


@pytest.mark.parametrize(
    "day, sunrise, sunset",
    [
        ((2026, 3, 7), "06:32", "18:07"),   # the day before clocks go forward
        ((2026, 3, 8), "07:30", "19:08"),
        ((2026, 10, 31), "07:34", "18:09"),  # the day before clocks go back
        ((2026, 11, 1), "06:35", "17:07"),
    ],
)
def test_sun_times_follow_daylight_saving_changes(day, sunrise, sunset):
    window, is_active = active_window(at(12, 0, day), SUN)
    assert is_active
    assert (window.start.strftime("%H:%M"), window.end.strftime("%H:%M")) == (sunrise, sunset)
    assert window.start.date() == window.end.date() == date(*day)


def test_a_fixed_time_skipped_by_the_clock_change_moves_forward():
    s = replace(SUN, active_start_source=FIXED, active_start=time(2, 30))
    day = (2026, 3, 8)  # 02:00-03:00 doesn't exist
    window, _ = active_window(at(12, 0, day), s)
    assert window.start.strftime("%H:%M") == "03:30"
    assert active_window(datetime(2026, 3, 8, 7, 29, tzinfo=UTC), s)[1] is False
    assert active_window(datetime(2026, 3, 8, 7, 30, tzinfo=UTC), s)[1] is True


LONGYEARBYEN = Settings(
    timezone="Arctic/Longyearbyen", latitude=78.2232, longitude=15.6267,
    active_start_source=SUNRISE, active_end_source=SUNSET,
)


@pytest.mark.parametrize(
    "day, why",
    [((2026, 6, 21), "the sun doesn't set on Jun 21"), ((2026, 12, 21), "the sun doesn't rise on Dec 21")],
)
def test_polar_day_and_night_use_the_fallback_times(day, why):
    zone = ZoneInfo("Arctic/Longyearbyen")
    window, is_active = active_window(datetime(*day, 12, 0, tzinfo=zone), LONGYEARBYEN)
    assert is_active
    assert (window.start_source, window.end_source) == (FIXED, FIXED)
    assert (window.start.strftime("%H:%M"), window.end.strftime("%H:%M")) == ("06:00", "23:00")
    assert window.notes == (
        f"No sunrise: {why} at this latitude. Using the fallback time 06:00.",
        f"No sunset: {why} at this latitude. Using the fallback time 23:00.",
    )
    assert active_window(datetime(*day, 23, 30, tzinfo=zone), LONGYEARBYEN)[1] is False


TROMSO = Settings(timezone="Europe/Oslo", latitude=69.6492, longitude=18.9553,
                  active_start_source=SUNRISE, active_end=time(12, 0))


def test_the_last_sunrise_before_polar_day_is_used_not_the_fallback():
    # May 18, 2026 in Tromsø: the sun rises at 00:51 and doesn't set again until July.
    oslo = ZoneInfo("Europe/Oslo")
    window, is_active = active_window(datetime(2026, 5, 18, 1, 0, tzinfo=oslo), TROMSO)
    assert is_active and window.start_source == SUNRISE and not window.notes
    assert hhmm(window) == ("05-18 00:51", "05-18 12:00")
    window, _ = active_window(datetime(2026, 5, 19, 7, 0, tzinfo=oslo), TROMSO)
    assert window.start_source == FIXED and hhmm(window) == ("05-19 06:00", "05-19 12:00")
    assert window.notes == (
        "No sunrise: the sun doesn't set on May 19 at this latitude. Using the fallback time 06:00.",)


def test_a_fallback_that_makes_the_window_overnight_keeps_its_note():
    # No sunset today, so the 06:00 fallback, which is before the 18:00 start: the window runs to
    # tomorrow's sunset, and the reason has to stay visible.
    s = replace(SUN, active_start_source=FIXED, active_start=time(18, 0), active_end=time(6, 0))
    sets = fake_sun({date(2026, 7, 15): (None, None), date(2026, 7, 16): (None, time(20, 0))})
    window, is_active = active_window(at(19, 0), s, sets)
    assert is_active and hhmm(window) == ("07-15 18:00", "07-16 20:00")
    assert (window.start_source, window.end_source) == (FIXED, SUNSET)
    assert window.notes == (
        "No sunset: the sun doesn't rise on Jul 15 at this latitude. Using the fallback time 06:00.",
        "So the active hours run overnight to the next day's stop.",
    )


def test_an_overnight_window_notes_a_fallback_on_either_day():
    s = replace(SUN, active_start_source=FIXED, active_start=time(18, 0), active_end=time(6, 0))
    window, _ = active_window(at(19, 0), s, fake_sun(default=(None, None)))
    assert hhmm(window) == ("07-15 18:00", "07-16 06:00") and window.end_source == FIXED
    assert window.notes == (
        "No sunset: the sun doesn't rise on Jul 15 at this latitude. Using the fallback time 06:00.",
        "So the active hours run overnight to the next day's stop.",
        "No sunset: the sun doesn't rise on Jul 16 at this latitude. Using the fallback time 06:00.",
    )
    # Tomorrow's fallback alone, when today's sunset is real but before the start.
    sets = fake_sun({date(2026, 7, 15): (None, time(17, 0)), date(2026, 7, 16): (None, None)})
    window, _ = active_window(at(19, 0), s, sets)
    assert window.notes == (
        "No sunset: the sun doesn't rise on Jul 16 at this latitude. Using the fallback time 06:00.",)


def test_fixed_hours_are_decided_and_reported_on_the_wall_clock_when_clocks_go_forward():
    # March 8, 2026: 02:00-03:00 doesn't exist in New York. 02:30-04:00 is active from 03:00, as it
    # always was, and is reported as configured, not moved to 03:30.
    s = Settings(active_start=time(2, 30), active_end=time(4, 0))
    for utc_hour, minute, active in ((6, 59, False), (7, 0, True), (7, 15, True), (7, 59, True), (8, 0, False)):
        window, is_active = active_window(datetime(2026, 3, 8, utc_hour, minute, tzinfo=UTC), s)
        assert is_active is active
        assert window.wall_clock and hhmm(window) == ("03-08 02:30", "03-08 04:00")
    d = decide(datetime(2026, 3, 8, 7, 15, tzinfo=UTC), s, None, BASELINED)
    assert d.in_active_hours and d.window.start.strftime("%H:%M") == "02:30"


def test_fixed_hours_are_decided_and_reported_on_the_wall_clock_when_clocks_go_back():
    # November 1, 2026: 01:00-02:00 happens twice. 01:30-03:00 is inactive at 01:15 both times.
    s = Settings(active_start=time(1, 30), active_end=time(3, 0))
    for utc_hour, minute, active in ((5, 15, False), (5, 30, True), (6, 15, False), (6, 30, True), (8, 0, False)):
        window, is_active = active_window(datetime(2026, 11, 1, utc_hour, minute, tzinfo=UTC), s)
        assert is_active is active
        assert window.wall_clock and hhmm(window) == ("11-01 01:30", "11-01 03:00")


def test_window_starting_is_todays_even_while_last_nights_is_running():
    overnight = Settings(active_start=time(20, 0), active_end=time(4, 0))
    assert hhmm(active_window(at(3, 0), overnight)[0]) == ("07-14 20:00", "07-15 04:00")
    assert hhmm(window_starting(date(2026, 7, 15), overnight)) == ("07-15 20:00", "07-16 04:00")
    assert hhmm(window_starting(date(2026, 7, 15), SUN)) == ("07-15 05:55", "07-15 20:33")


def test_only_the_missing_end_falls_back():
    window, is_active = active_window(at(12, 0), SUN, fake_sun(default=(None, time(20, 0))))
    assert is_active and hhmm(window) == ("07-15 06:00", "07-15 20:00")
    assert (window.start_source, window.end_source) == (FIXED, SUNSET)
    assert window.notes == ("No sunrise: there is no sunrise on Jul 15 at this location. Using the fallback time 06:00.",)


def test_a_calculation_error_falls_back():
    def broken(start, end, latitude, longitude):
        raise ZeroDivisionError

    window, is_active = active_window(at(12, 0), SUN, broken)
    assert is_active and (window.start_source, window.end_source) == (FIXED, FIXED)
    assert "couldn't be calculated (ZeroDivisionError)" in window.notes[0]


@pytest.mark.parametrize(
    "zone, latitude, longitude, sunrise, sunset",
    [
        ("Pacific/Kiritimati", 1.8721, -157.4278, "06:24", "18:38"),  # UTC+14
        ("Pacific/Pago_Pago", -14.2756, -170.7020, "06:46", "18:03"),  # UTC-11
    ],
)
def test_sun_events_are_the_ones_on_the_local_date_either_side_of_the_date_line(
    zone, latitude, longitude, sunrise, sunset
):
    s = Settings(timezone=zone, latitude=latitude, longitude=longitude,
                 active_start_source=SUNRISE, active_end_source=SUNSET)
    window, is_active = active_window(datetime(2026, 6, 21, 12, 0, tzinfo=ZoneInfo(zone)), s)
    assert is_active and not window.notes
    assert window.start.date() == window.end.date() == date(2026, 6, 21)
    assert (window.start.strftime("%H:%M"), window.end.strftime("%H:%M")) == (sunrise, sunset)


def test_a_zone_far_from_solar_time_still_gets_the_events_of_its_own_date():
    # UTC+14 with a longitude on the other side of the date line and a 21-hour day: the sun sets at
    # 00:13 local and rises at 03:35, both on June 10.
    zone = ZoneInfo("Pacific/Kiritimati")
    s = Settings(timezone="Pacific/Kiritimati", latitude=64.0, longitude=-178.75,
                 active_start=time(0, 5), active_end_source=SUNSET)
    window, is_active = active_window(datetime(2026, 6, 10, 0, 10, tzinfo=zone), s)
    assert is_active and not window.notes and window.end_source == SUNSET
    assert hhmm(window) == ("06-10 00:05", "06-10 00:13")
    s = replace(s, active_start_source=SUNRISE, active_end_source=FIXED, active_end=time(12, 0))
    assert hhmm(active_window(datetime(2026, 6, 10, 5, 0, tzinfo=zone), s)[0]) == ("06-10 03:35", "06-10 12:00")


def test_an_event_that_rounds_across_midnight_belongs_to_the_date_it_rounds_into():
    # 23:59:40 rounds to 00:00 the next day; 00:00:20 stays on its own.
    late = datetime(2026, 7, 14, 23, 59, 40, tzinfo=NY).astimezone(UTC)
    s = replace(SUN, active_end_source=FIXED, active_end=time(12, 0))
    rises = fake_sun({date(2026, 7, 14): (late, None), date(2026, 7, 15): (None, None)})
    window, _ = active_window(at(6, 0), s, rises)
    assert hhmm(window) == ("07-15 00:00", "07-15 12:00") and window.start_source == SUNRISE
    window = window_starting(date(2026, 7, 14), s, rises)
    assert window.start_source == FIXED and "there is no sunrise on Jul 14" in window.notes[0]


def test_the_stop_is_the_first_sunset_after_the_start_when_a_date_has_two():
    # Tromsø as polar day ends, 2026: sunsets at 00:38 and sunrise at 01:05 on July 26; on July 27
    # sunsets at 00:13 and 23:59 around a 01:29 sunrise.
    oslo = ZoneInfo("Europe/Oslo")
    s = Settings(timezone="Europe/Oslo", latitude=69.6492, longitude=18.9553,
                 active_start_source=SUNRISE, active_end_source=SUNSET)

    def check(*local):
        return active_window(datetime(*local, tzinfo=oslo), s)

    window, is_active = check(2026, 7, 26, 12, 0)
    assert is_active and hhmm(window) == ("07-26 01:05", "07-27 00:13") and not window.notes
    assert check(2026, 7, 27, 0, 12)[1] is True
    for hour, minute in ((0, 13), (0, 30), (1, 28)):  # closed from the first sunset until sunrise
        assert check(2026, 7, 27, hour, minute)[1] is False
    window, is_active = check(2026, 7, 27, 1, 29)
    assert is_active and hhmm(window) == ("07-27 01:29", "07-27 23:59")
    assert check(2026, 7, 27, 23, 59)[1] is False


def test_two_sunsets_on_one_date_with_stand_in_sun_times():
    two = fake_sun({date(2026, 7, 15): (time(1, 30), [time(0, 15), time(23, 50)]),
                    date(2026, 7, 14): (time(1, 0), time(0, 30)), date(2026, 7, 16): (time(1, 45), time(23, 40))})
    window, is_active = active_window(at(12, 0, (2026, 7, 14)), SUN, two)
    assert is_active and hhmm(window) == ("07-14 01:00", "07-15 00:15")  # not 23:50
    assert active_window(at(0, 20), SUN, two)[1] is False
    assert hhmm(active_window(at(12, 0), SUN, two)[0]) == ("07-15 01:30", "07-15 23:50")


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"active_start_source": SUNSET}, "start at a fixed time or at sunrise"),
        ({"active_end_source": SUNRISE}, "end at a fixed time or at sunset"),
        ({"active_start_source": "noon"}, "start at a fixed time or at sunrise"),
        ({"active_start_source": SUNRISE}, "need the greenhouse latitude and longitude"),
        ({"active_end_source": SUNSET}, "need the greenhouse latitude and longitude"),
        ({"latitude": 38.9}, "both latitude and longitude"),
        ({"longitude": -77.0}, "both latitude and longitude"),
        ({"latitude": 90.1, "longitude": 0.0}, "latitude must be between -90 and 90"),
        ({"latitude": 0.0, "longitude": -180.5}, "longitude must be between -180 and 180"),
        ({"latitude": float("nan"), "longitude": 0.0}, "latitude must be a number"),
        ({"latitude": "38.9", "longitude": 0.0}, "latitude must be a number"),
        ({"latitude": True, "longitude": 0.0}, "latitude must be a number"),
        # Equal times stay rejected when they're only fallbacks.
        ({"active_start": time(6, 0), "active_end": time(6, 0), "active_start_source": SUNRISE,
          "active_end_source": SUNSET, **WASHINGTON}, "must not be empty"),
    ],
)
def test_settings_reject_invalid_window_sources_and_locations(changes, message):
    with pytest.raises(ValueError, match=message):
        Settings(**changes)


def test_a_location_alone_is_allowed_and_integers_are_accepted():
    assert Settings(latitude=39, longitude=-77).uses_sun is False
    assert Settings(latitude=39, longitude=-77, active_end_source=SUNSET).uses_sun is True


def test_decide_uses_the_sun_window_and_reports_it():
    now = at(5, 30)  # before the 05:55 sunrise
    d = decide(now, SUN, reading(now, 105), HOT)
    assert (d.desired_on, d.reason, d.in_active_hours) == (False, Reason.NIGHT, False)
    assert hhmm(d.window) == ("07-15 05:55", "07-15 20:33")
    now = at(5, 56)
    d = decide(now, SUN, reading(now, 105), BASELINED)
    assert (d.desired_on, d.reason, d.in_active_hours) == (True, Reason.TOO_HOT, True)


def test_cycles_run_outside_a_sun_window():
    now = at(4, 5)
    d = decide(now, SUN, reading(now, 105), HOT)
    assert (d.desired_on, d.reason, d.in_cycle, d.in_active_hours) == (True, Reason.CYCLE, True, False)


def test_decide_accepts_a_stand_in_for_the_sun_calculation():
    now = at(21, 0)
    d = decide(now, SUN, reading(now, 105), BASELINED, daylight=fake_sun(default=(time(6, 0), time(22, 0))))
    assert d.in_active_hours and d.window.end.strftime("%H:%M") == "22:00"
