from dataclasses import replace
from datetime import time, timedelta

import pytest

from greenhouse import actuation, appconfig
from greenhouse.alerts import SWEEP_EVERY, Snoozer, sync_snoozes
from greenhouse.controller import Settings
from greenhouse.store import CONFIG, CONTROLLER, STATUS
from greenhouse.worker import Deadline, run_tick
from tests.fakes import Clock, FakeFans, FakeSensors, FakeSnoozes, utc

# 12:20 New York time, inside active hours and outside the :05-:07 cycle.
NOON = utc(2026, 7, 15, 16, 20)
ON, OFF = "start_greenhouse_fans", "stop_greenhouse_fans"


@pytest.fixture
def make(store_factory):
    def build(temp=80.0, enabled=True, sensor="s1", **config_changes):
        clock = Clock(NOON)
        # Fetch every tick unless a test is about polling; most tests are about decisions.
        config_changes.setdefault("sensor_poll_interval", timedelta(minutes=1))
        config = replace(
            appconfig.AppConfig(), actuation_enabled=enabled, active_sensor_id=sensor, **config_changes
        )
        store = store_factory({CONFIG: appconfig.to_dict(config)})
        sensors = FakeSensors(clock, temps={"s1": temp})
        return store, sensors, FakeFans(), clock

    return build


def tick(store, sensors, fans, clock, **kw):
    return run_tick(store, sensors, fans, now=clock, **kw)


def controller(store):
    return actuation.from_dict(store.read_raw(CONTROLLER))


def test_hot_greenhouse_turns_fans_on_once(make):
    store, sensors, fans, clock = make(temp=101)
    assert tick(store, sensors, fans, clock).outcome == "sent"
    assert fans.sent == [ON]
    for _ in range(10):
        clock.advance(minutes=1)
        assert tick(store, sensors, fans, clock).outcome == "planned"
    assert fans.sent == [ON]
    assert controller(store).lease is None
    kinds = [e["kind"] for e in store.recent_events()]
    assert kinds == ["command_accepted"]


def test_reassert_after_thirty_minutes(make):
    store, sensors, fans, clock = make(temp=101)
    tick(store, sensors, fans, clock)
    clock.advance(minutes=30)
    tick(store, sensors, fans, clock)
    assert fans.sent == [ON, ON]


def test_cools_down_through_band_then_off(make):
    store, sensors, fans, clock = make(temp=101)
    tick(store, sensors, fans, clock)
    for temp in (95, 91, 90):
        sensors.temps["s1"] = temp
        clock.advance(minutes=1)
        tick(store, sensors, fans, clock)
    assert fans.sent == [ON]
    sensors.temps["s1"] = 89
    clock.advance(minutes=1)
    tick(store, sensors, fans, clock)
    assert fans.sent == [ON, OFF]


def test_shadow_mode_sends_nothing_but_records_status(make):
    store, sensors, fans, clock = make(temp=101, enabled=False)
    result = tick(store, sensors, fans, clock)
    assert result.outcome == "planned" and fans.sent == []
    status = store.read_raw(STATUS)
    assert status["desired_on"] is True and status["send_due"] is True
    assert status["actuation_enabled"] is False
    assert controller(store).last_command is None


SUN_SETTINGS = Settings(
    active_start_source="sunrise", active_end_source="sunset", latitude=38.9072, longitude=-77.0369)


def test_status_and_log_record_the_window_and_its_sources(make):
    store, sensors, fans, clock = make(temp=101, controller=SUN_SETTINGS)
    result = tick(store, sensors, fans, clock)
    assert result.outcome == "sent"
    window = store.read_raw(STATUS)["active_window"]
    assert window["start"] == utc(2026, 7, 15, 9, 55) and window["end"] == utc(2026, 7, 16, 0, 33)
    assert (window["start_source"], window["end_source"]) == ("sunrise", "sunset")
    assert (window["notes"], window["empty"], window["timezone"]) == ([], False, "America/New_York")
    detail = result.detail
    assert detail["window_start"] == "2026-07-15T05:55:00-04:00"
    assert detail["window_end"] == "2026-07-15T20:33:00-04:00"
    assert (detail["window_start_source"], detail["window_end_source"]) == ("sunrise", "sunset")
    assert detail["window_notes"] == []
    assert not any("latitude" in key or "longitude" in key for key in detail)


def test_fixed_window_is_recorded_too(make):
    store, sensors, fans, clock = make()
    result = tick(store, sensors, fans, clock)
    window = store.read_raw(STATUS)["active_window"]
    assert (window["start_source"], window["end_source"]) == ("fixed", "fixed")
    assert result.detail["window_start"] == "2026-07-15T06:00:00-04:00"
    assert result.detail["window_end"] == "2026-07-15T23:00:00-04:00"
    assert result.detail["window_wall_clock"] is True
    assert (window["start_time"], window["end_time"]) == ("06:00", "23:00")
    assert (window["start_date"], window["end_date"]) == ("2026-07-15", "2026-07-15")


def test_fixed_hours_in_a_skipped_hour_are_recorded_as_configured(make):
    store, sensors, fans, clock = make(controller=Settings(active_start=time(2, 30), active_end=time(4, 0)))
    clock.t = utc(2026, 3, 8, 7, 15)  # 03:15 in New York; 02:30 was skipped
    result = tick(store, sensors, fans, clock)
    status = store.read_raw(STATUS)
    assert status["in_active_hours"] is True
    assert (status["active_window"]["start_time"], status["active_window"]["end_time"]) == ("02:30", "04:00")
    assert result.detail["window_start"].startswith("2026-03-08T02:30:00")


def test_a_fallback_that_makes_the_window_overnight_is_in_status_and_log(make):
    # Tromsø on July 25, 2026: the sun is still up all day, so the stop falls back to 06:00, before
    # the 18:00 start; the first sunset since May comes at 00:38 that night.
    tromso = Settings(timezone="Europe/Oslo", latitude=69.6492, longitude=18.9553,
                      active_start=time(18, 0), active_end=time(6, 0), active_end_source="sunset")
    store, sensors, fans, clock = make(controller=tromso)
    clock.t = utc(2026, 7, 25, 18, 0)  # 20:00 in Tromsø
    result = tick(store, sensors, fans, clock)
    notes = [
        "No sunset: the sun doesn't set on Jul 25 at this latitude. Using the fallback time 06:00.",
        "So the active hours run overnight to the next day's stop.",
    ]
    window = store.read_raw(STATUS)["active_window"]
    assert window["notes"] == notes and result.detail["window_notes"] == notes
    assert (window["start"], window["end"]) == (utc(2026, 7, 25, 16, 0), utc(2026, 7, 25, 22, 38))
    assert (window["end_source"], result.detail["window_end_source"]) == ("sunset", "sunset")
    assert result.detail["window_wall_clock"] is False and "start_time" not in window
    assert store.read_raw(STATUS)["in_active_hours"] is True


def test_after_sunset_hot_fans_go_off_but_cycles_still_run(make):
    store, sensors, fans, clock = make(temp=105, controller=SUN_SETTINGS)
    tick(store, sensors, fans, clock)
    assert fans.sent == [ON]
    clock.t = utc(2026, 7, 16, 0, 33)  # 20:33, the sunset minute: exclusive
    result = tick(store, sensors, fans, clock)
    assert fans.sent == [ON, OFF] and result.detail["reason"] == "outside active hours"
    clock.t = utc(2026, 7, 16, 1, 5)  # 21:05, a cycle minute
    result = tick(store, sensors, fans, clock)
    assert fans.sent == [ON, OFF, ON] and result.detail["reason"] == "scheduled cycle"


def test_polar_fallback_note_rides_on_the_one_tick_record(make, caplog):
    polar = Settings(timezone="Arctic/Longyearbyen", latitude=78.2232, longitude=15.6267,
                     active_start_source="sunrise", active_end_source="sunset")
    store, sensors, fans, clock = make(controller=polar)
    with caplog.at_level("INFO", logger="greenhouse.worker"):
        result = tick(store, sensors, fans, clock)
    assert result.detail["window_notes"] == [
        "No sunrise: the sun doesn't set on Jul 15 at this latitude. Using the fallback time 06:00.",
        "No sunset: the sun doesn't set on Jul 15 at this latitude. Using the fallback time 23:00.",
    ]
    assert (result.detail["window_start_source"], result.detail["window_end_source"]) == ("fixed", "fixed")
    assert store.read_raw(STATUS)["active_window"]["notes"] == result.detail["window_notes"]
    ticks = [r for r in caplog.records if getattr(r, "json", {}).get("event") == "tick"]
    assert len(ticks) == 1


def test_decision_and_status_share_one_clock_read(make):
    store, sensors, fans, clock = make()
    reads = []

    def ticking():
        reads.append(clock.t)
        clock.advance(seconds=3)
        return reads[-1]

    # Every clock read is three seconds later, and the reads straddle 23:00, the end of active hours.
    clock.t = utc(2026, 7, 16, 2, 59, 50)
    result = run_tick(store, sensors, fans, now=ticking)
    status = store.read_raw(STATUS)
    assert status["in_active_hours"] == (status["updated_at"] < utc(2026, 7, 16, 3, 0))
    assert reads[0] < utc(2026, 7, 16, 3, 0) < reads[-1]
    assert status["active_window"]["end"] == utc(2026, 7, 16, 3, 0) and result.outcome == "sent"


def test_no_sensor_linked_never_calls_sensorpush_and_waits_for_baseline(make):
    store, sensors, fans, clock = make(sensor=None)
    clock.t = utc(2026, 7, 15, 16, 5)  # mid-cycle
    result = tick(store, sensors, fans, clock)
    assert sensors.calls == 0 and fans.sent == []
    assert result.detail["sensor_error"] == "no sensor linked"
    assert result.detail["reason"] == "waiting for the first fresh reading"


def test_sensor_failure_after_baseline_freezes_and_cycles_continue(make):
    store, sensors, fans, clock = make(temp=80)
    tick(store, sensors, fans, clock)
    assert fans.sent == [OFF]
    sensors.fail = True
    clock.t = utc(2026, 7, 15, 17, 5)  # 13:05 local, cycle starts
    tick(store, sensors, fans, clock)
    clock.advance(minutes=2)
    tick(store, sensors, fans, clock)
    assert fans.sent == [OFF, ON, OFF]
    assert store.read_raw(STATUS)["sensor_fresh"] is False


def test_stale_reading_is_not_fresh(make):
    store, sensors, fans, clock = make(temp=101)
    sensors.age = timedelta(days=99)  # the dead HT1 still returns a July sample as "latest"
    result = tick(store, sensors, fans, clock)
    assert result.detail["sensor_fresh"] is False and fans.sent == []


def test_ifttt_failure_is_resent_next_tick(make):
    store, sensors, fans, clock = make(temp=101)
    fans.fail_status = 500
    assert tick(store, sensors, fans, clock).outcome == "failed"
    assert controller(store).last_command.result == actuation.FAILED
    fans.fail_status = None
    clock.advance(minutes=1)
    assert tick(store, sensors, fans, clock).outcome == "sent"
    assert fans.sent == [ON]


def test_ifttt_timeout_is_failed_not_accepted(make):
    store, sensors, fans, clock = make(temp=101)
    fans.raise_timeout = True
    tick(store, sensors, fans, clock)
    assert controller(store).last_command.result == actuation.FAILED


def test_overlapping_tick_is_skipped(make):
    store, sensors, fans, clock = make(temp=101)
    store.tick_acquire("other-tick", clock())
    result = tick(store, sensors, fans, clock)
    assert result.outcome == "skipped" and fans.sent == [] and sensors.calls == 0
    assert controller(store).lease.owner == "other-tick"  # our finally must not release theirs


def test_kill_switch_flipped_mid_tick_prevents_send(make):
    store, sensors, fans, clock = make(temp=101)
    original = store.tick_guard

    def flip_then_guard(*args, **kwargs):
        store.update_config(lambda c: replace(c, actuation_enabled=False), "jeff", "actuation_disabled", clock())
        return original(*args, **kwargs)

    store.tick_guard = flip_then_guard
    result = tick(store, sensors, fans, clock)
    assert result.outcome == "refused" and result.detail["refusal"] == "actuation disabled"
    assert fans.sent == []
    assert controller(store).last_command.aborted_before_send


def test_exhausted_budget_refuses_to_send(make):
    store, sensors, fans, clock = make(temp=101)
    times = iter([0.0, 0.0, 0.0, 15.0, 15.0, 15.0, 15.0])
    deadline = Deadline(timedelta(seconds=20), clock=lambda: next(times, 15.0))
    result = tick(store, sensors, fans, clock, deadline=deadline)
    assert result.outcome == "refused" and result.detail["refusal"] == "execution budget exhausted"
    assert fans.sent == []


def test_crash_after_dispatch_then_reconcile_then_resume(make):
    store, sensors, fans, clock = make(temp=101)
    original = store.tick_record

    def crash(*args, **kwargs):
        raise RuntimeError("process killed after IFTTT accepted the call")

    store.tick_record = crash
    with pytest.raises(RuntimeError):
        tick(store, sensors, fans, clock)
    store.tick_record = original
    assert fans.sent == [ON]
    assert controller(store).last_command.result == actuation.PENDING

    clock.advance(seconds=90)
    outcome = store.reconcile("jeff", clock())
    assert outcome == "pending command marked unknown"
    assert controller(store).command_state_uncertain

    clock.advance(minutes=1)
    assert tick(store, sensors, fans, clock).outcome == "sent"
    assert not controller(store).command_state_uncertain


def test_manual_override_is_applied_by_the_next_tick(make):
    store, sensors, fans, clock = make(temp=80)
    tick(store, sensors, fans, clock)
    store.set_override(True, clock() + timedelta(hours=1), "jeff", clock())
    clock.advance(minutes=1)
    tick(store, sensors, fans, clock)
    assert fans.sent == [OFF, ON]
    clock.advance(hours=1)
    tick(store, sensors, fans, clock)
    assert fans.sent == [OFF, ON, OFF]


def test_linked_sensor_change_takes_effect_next_tick(make):
    store, sensors, fans, clock = make(temp=80)
    sensors.temps["s9"] = 101
    tick(store, sensors, fans, clock)
    store.update_config(lambda c: replace(c, active_sensor_id="s9"), "jeff", "sensor_linked", clock())
    clock.advance(minutes=1)
    result = tick(store, sensors, fans, clock)
    assert result.detail["sensor_id"] == "s9" and fans.sent == [OFF, ON]


def test_worker_fetches_on_its_poll_interval_and_reuses_the_reading_between(make):
    store, sensors, fans, clock = make(temp=80, sensor_poll_interval=timedelta(minutes=2))
    fetched = []
    for _ in range(5):
        fetched.append(tick(store, sensors, fans, clock).detail["sensor_fetched"])
        clock.advance(minutes=1)
    assert fetched == [True, False, True, False, True] and sensors.calls == 3
    status = store.read_raw(STATUS)
    assert status["reading"]["temperature_f"] == 80 and status["sensor_fetched_at"] == NOON + timedelta(minutes=4)


def test_reused_reading_keeps_its_age_so_it_still_goes_stale(make):
    store, sensors, fans, clock = make(temp=101, sensor_poll_interval=timedelta(minutes=2))
    sensors.age = timedelta(minutes=19, seconds=30)
    assert tick(store, sensors, fans, clock).detail["sensor_fresh"] is True
    clock.advance(minutes=1)
    result = tick(store, sensors, fans, clock)
    assert result.detail["sensor_fetched"] is False and result.detail["sensor_fresh"] is False


def test_new_sensor_waits_for_its_first_fetch(make):
    store, sensors, fans, clock = make(temp=80, sensor_poll_interval=timedelta(minutes=2))
    sensors.temps["s9"] = 101
    tick(store, sensors, fans, clock)
    store.update_config(lambda c: replace(c, active_sensor_id="s9"), "jeff", "sensor_linked", clock())
    clock.advance(minutes=1)
    waiting = tick(store, sensors, fans, clock)
    assert waiting.detail["sensor_fetched"] is False and waiting.detail["temperature_f"] is None
    clock.advance(minutes=1)
    assert tick(store, sensors, fans, clock).detail["temperature_f"] == 101


def test_sensorpush_calls_share_one_per_rolling_minute(make):
    store, *_ = make(sensor_poll_interval=timedelta(minutes=3))
    t0 = NOON

    def at(seconds):
        return t0 + timedelta(seconds=seconds)

    assert store.consume_sensorpush_call("worker", at(0))
    assert not store.consume_sensorpush_call("admin", at(30))  # within 60 s of the worker's call
    assert not store.consume_sensorpush_call("worker", at(60))  # not due yet
    assert store.consume_sensorpush_call("admin", at(60))
    assert not store.consume_sensorpush_call("admin", at(110))  # within 60 s of the last call
    # 65 s after the last call, but the worker's next fetch (at 165 s) is under a minute away.
    assert not store.consume_sensorpush_call("admin", at(125))
    assert store.consume_sensorpush_call("worker", at(165))


def test_cap_holds_across_a_clock_minute_boundary(make):
    store, *_ = make(sensor=None)
    assert store.consume_sensorpush_call("admin", utc(2026, 7, 15, 16, 20, 59))
    assert not store.consume_sensorpush_call("admin", utc(2026, 7, 15, 16, 21, 0))
    assert store.consume_sensorpush_call("admin", utc(2026, 7, 15, 16, 21, 59))


def test_admin_pages_stop_yielding_to_an_idle_worker(make):
    store, *_ = make(sensor_poll_interval=timedelta(minutes=2))
    assert store.consume_sensorpush_call("admin", NOON)  # the worker has never fetched
    assert store.consume_sensorpush_call("worker", NOON + timedelta(minutes=1))
    # The job is paused: once the worker is overdue by WORKER_IDLE_AFTER, admin pages may call.
    assert not store.consume_sensorpush_call("admin", NOON + timedelta(minutes=4))
    assert store.consume_sensorpush_call("admin", NOON + timedelta(minutes=5))


def test_a_stored_cap_cannot_raise_the_limit(store_factory):
    # An older config document that still carries a cap above one is ignored.
    store = store_factory({CONFIG: {"sensorpush_calls_per_minute": 5}})
    assert store.consume_sensorpush_call("admin", NOON)
    assert not store.consume_sensorpush_call("admin", NOON + timedelta(seconds=30))


def test_worker_sensor_call_is_a_single_request(make):
    store, sensors, fans, clock = make()
    tick(store, sensors, fans, clock)
    (policy,) = sensors.policies
    assert policy.attempts == 1 and not policy.reauth_retry


def test_every_event_expires_after_retention(make):
    from greenhouse.store import EVENT_RETENTION

    store, sensors, fans, clock = make(temp=101)
    tick(store, sensors, fans, clock)
    store.add_event("note", "jeff", clock())
    events = store.recent_events()
    assert len(events) == 2
    assert all(e["expire_at"] == e["at"] + EVENT_RETENTION for e in events)


# --- season switch and separate cycle / temperature switches -------------------------------------

POLICIES = ("projects/p/alertPolicies/1", "projects/p/alertPolicies/2")


def config(store):
    return appconfig.from_dict(store.read_raw(CONFIG))


def switches(cycles=True, temperature=True):
    return Settings(cycles_enabled=cycles, temperature_control_enabled=temperature)


def test_paused_season_reads_nothing_and_sends_nothing(make):
    store, sensors, fans, clock = make(temp=101, control_enabled=False)
    result = tick(store, sensors, fans, clock)
    assert result.outcome == "paused" and fans.sent == [] and sensors.calls == 0
    assert "sensor_fresh" not in result.detail  # never counted by the stale-reading alert
    status = store.read_raw(STATUS)
    assert status["paused"] is True
    assert controller(store).lease is None


def test_pausing_mid_tick_prevents_send(make):
    store, sensors, fans, clock = make(temp=101)
    original = store.tick_guard

    def pause_then_guard(*args, **kwargs):
        store.set_control_enabled(False, "jeff", clock())
        return original(*args, **kwargs)

    store.tick_guard = pause_then_guard
    result = tick(store, sensors, fans, clock)
    assert result.outcome == "refused" and result.detail["refusal"] == "control paused"
    assert fans.sent == []


def test_resume_resends_despite_the_reassert_interval(make):
    store, sensors, fans, clock = make(temp=101)
    tick(store, sensors, fans, clock)
    assert fans.sent == [ON]
    store.set_control_enabled(False, "jeff", clock())
    clock.advance(minutes=1)
    assert tick(store, sensors, fans, clock).outcome == "paused"
    # The fans were run by hand while paused; ON is still desired, and the last ON was minutes ago.
    store.set_control_enabled(True, "jeff", clock())
    assert controller(store).command_state_uncertain
    clock.advance(minutes=1)
    result = tick(store, sensors, fans, clock)
    assert result.outcome == "sent" and fans.sent == [ON, ON]
    assert not controller(store).command_state_uncertain


def test_set_control_enabled_is_audited_and_idempotent(make):
    store, sensors, fans, clock = make()
    assert store.set_control_enabled(False, "jeff", clock()) is True
    assert store.set_control_enabled(False, "jeff", clock()) is False
    c = config(store)
    assert c.control_enabled is False and c.alerts_in_sync is False and c.alerts_revision == 1
    assert [e["kind"] for e in store.recent_events()] == ["control_paused"]


def test_cycles_only_runs_without_a_sensor_or_baseline(make):
    store, sensors, fans, clock = make(sensor=None, controller=switches(temperature=False))
    clock.t = utc(2026, 7, 15, 16, 5)  # 12:05 local, cycle starts
    result = tick(store, sensors, fans, clock)
    assert result.outcome == "sent" and fans.sent == [ON]
    assert result.detail["reason"] == "scheduled cycle"
    assert result.detail["temperature_control"] is False  # so the stale-reading alert ignores it
    clock.advance(minutes=2)
    tick(store, sensors, fans, clock)
    assert fans.sent == [ON, OFF]
    assert tick(store, sensors, fans, clock).detail["reason"] == "temperature control off"


def test_temperature_control_off_ignores_heat(make):
    store, sensors, fans, clock = make(temp=105, controller=switches(temperature=False))
    result = tick(store, sensors, fans, clock)
    assert result.detail["desired_on"] is False and fans.sent == [OFF]


def test_tick_log_marks_temperature_control_on(make):
    store, sensors, fans, clock = make(temp=80)
    detail = tick(store, sensors, fans, clock).detail
    assert detail["temperature_control"] is True and detail["control_enabled"] is True


# --- alert snoozes -----------------------------------------------------------------------------

def test_pause_then_resume_snoozes_then_ends(make):
    store, sensors, fans, clock = make()
    api = FakeSnoozes()
    snoozer = Snoozer(api, POLICIES)
    store.set_control_enabled(False, "jeff", clock())
    assert snoozer.reconcile(store, clock()) is True
    assert len(api.running(clock())) == 1 and api.created == [POLICIES]
    assert config(store).alerts_in_sync
    assert snoozer.reconcile(store, clock()) is True  # idempotent: no second snooze
    assert len(api.snoozes) == 1
    clock.advance(hours=1)
    store.set_control_enabled(True, "jeff", clock())
    assert snoozer.reconcile(store, clock()) is True
    assert api.running(clock()) == []


def test_lost_create_response_is_found_not_duplicated(make):
    store, sensors, fans, clock = make()
    api = FakeSnoozes(lose_create_response=True)
    snoozer = Snoozer(api, POLICIES)
    store.set_control_enabled(False, "jeff", clock())
    assert snoozer.reconcile(store, clock()) is False
    assert config(store).alerts_in_sync is False
    api.lose_create_response = False
    assert snoozer.reconcile(store, clock()) is True
    assert len(api.snoozes) == 1


def test_failed_resume_is_healed_by_the_next_tick(make):
    store, sensors, fans, clock = make()
    api = FakeSnoozes()
    snoozer = Snoozer(api, POLICIES)
    store.set_control_enabled(False, "jeff", clock())
    snoozer.reconcile(store, clock())
    clock.advance(hours=1)
    store.set_control_enabled(True, "jeff", clock())
    api.fail = True
    assert snoozer.reconcile(store, clock()) is False  # the admin's attempt
    assert config(store).alerts_in_sync is False
    api.fail = False
    clock.advance(minutes=1)
    tick(store, sensors, fans, clock, alerts=snoozer)
    assert config(store).alerts_in_sync
    assert api.running(clock()) == []


def test_quick_resume_stays_out_of_sync_until_the_snooze_really_ends(make):
    store, sensors, fans, clock = make()
    api = FakeSnoozes(min_length=timedelta(seconds=61))  # the API refuses to end it this soon
    snoozer = Snoozer(api, POLICIES)
    store.set_control_enabled(False, "jeff", clock())
    snoozer.reconcile(store, clock())
    clock.advance(seconds=3)
    store.set_control_enabled(True, "jeff", clock())
    assert snoozer.reconcile(store, clock()) is False
    assert config(store).alerts_in_sync is False and api.running(clock())
    clock.advance(minutes=1)
    tick(store, sensors, fans, clock, alerts=snoozer)
    assert config(store).alerts_in_sync and api.running(clock()) == []


@pytest.mark.parametrize("resume_closes_first", [True, False])
def test_overlapping_reconciles_never_hide_a_stray_snooze(make, resume_closes_first):
    store, sensors, fans, clock = make()
    api = FakeSnoozes()
    store.set_control_enabled(False, "jeff", clock())
    pause_rev, paused = store.alerts_begin()  # a pause reconcile starts; its POST is slow
    assert paused
    store.set_control_enabled(True, "jeff", clock())
    resume_rev, paused = store.alerts_begin()
    assert not paused
    assert sync_snoozes(api, POLICIES, False, clock(), 1.0) == "nothing snoozed"  # POST not landed yet
    api.create(POLICIES, clock(), clock() + timedelta(days=400), 1.0)  # now it lands
    closes = [(resume_rev, True), (pause_rev, True)]
    for revision, ok in closes if resume_closes_first else reversed(closes):
        store.alerts_finish(revision, ok, clock())
    assert config(store).alerts_in_sync is False
    clock.advance(minutes=1)
    tick(store, sensors, fans, clock, alerts=Snoozer(api, POLICIES))
    assert config(store).alerts_in_sync
    assert api.running(clock()) == []


def test_sweep_ends_a_snooze_left_by_a_crash(make):
    store, sensors, fans, clock = make()
    api = FakeSnoozes()
    snoozer = Snoozer(api, POLICIES)
    tick(store, sensors, fans, clock, alerts=snoozer)  # first sweep
    swept = config(store).alerts_swept_at
    assert swept == clock()
    # A crashed instance's snooze, created after the last sweep, with sync still marked.
    api.create(POLICIES, clock(), clock() + timedelta(days=400), 1.0)
    clock.advance(minutes=5)
    tick(store, sensors, fans, clock, alerts=snoozer)
    assert len(api.running(clock())) == 1  # not due yet
    clock.t = swept + SWEEP_EVERY
    tick(store, sensors, fans, clock, alerts=snoozer)
    assert api.running(clock()) == []


def test_paused_ticks_extend_a_snooze_near_its_end(make):
    store, sensors, fans, clock = make()
    api = FakeSnoozes()
    snoozer = Snoozer(api, POLICIES)
    store.set_control_enabled(False, "jeff", clock())
    snoozer.reconcile(store, clock())
    end = api.snoozes[0].end
    clock.t = end - timedelta(hours=12)
    tick(store, sensors, fans, clock, alerts=snoozer)
    assert len(api.snoozes) == 2 and api.running(end + timedelta(minutes=1))


def test_snooze_failure_never_fails_the_tick(make):
    store, sensors, fans, clock = make(temp=101)
    api = FakeSnoozes(fail=True)
    result = tick(store, sensors, fans, clock, alerts=Snoozer(api, POLICIES))
    assert result.outcome == "sent" and fans.sent == [ON]
