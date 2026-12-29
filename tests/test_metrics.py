"""Tests for the figures calculated from readings over time."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from euda_api.metrics import (
    Observation,
    VehicleMetrics,
    is_charging,
    is_plugged_in,
    summarize,
)

START = datetime(2026, 1, 12, 7, 0, tzinfo=UTC)  # a Monday, in ISO week 3

#: What charge() puts in at 11 kW: two hours, and the ramp down to zero over
#: the last five minutes, which the readings cannot tell apart from a step.
KWH = 11 * 2 + 11 / 2 * 5 / 60
#: ... for 30 %.
CAPACITY = KWH / 30 * 100


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def charge(tracker, begin, soc_from, soc_to, power=11.0, minutes=120, step=5):
    """Feed a charging session: steady power, then the settled charge."""
    tracker.add(Observation(at(begin), soc=soc_from))
    for minute in range(0, minutes + 1, step):
        tracker.add(Observation(at(begin + minute), charge_power=power))
    # Charging stopped, and a while later the settled state of charge.
    tracker.add(Observation(at(begin + minutes + 5), charge_power=0.0))
    tracker.add(Observation(at(begin + minutes + 20), soc=soc_to))
    # A session only ends once charging has not resumed for a while.
    tracker.add(Observation(at(begin + minutes + 60), temperature=5.0))


def drive(tracker, begin, soc_from, soc_to, km_from, km_to, temperature=5.0):
    tracker.add(Observation(at(begin), soc=soc_from, odometer=km_from))
    tracker.add(Observation(at(begin + 1), temperature=temperature))
    tracker.add(Observation(at(begin + 60), odometer=km_to))
    tracker.add(Observation(at(begin + 61), soc=soc_to))


def test_capacity_from_a_charging_session():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)

    assert tracker.sessions == 1
    assert tracker.charged_kwh == pytest.approx(KWH)
    assert tracker.own_capacity == pytest.approx(CAPACITY, abs=0.05)
    session = tracker.last_session
    assert session["energy"] == pytest.approx(KWH, abs=0.005)
    # Not above the peak, though the ramp down adds energy after the last reading.
    assert session["average_power"] == 11.0
    assert (session["type"], session["soc_start"], session["soc_end"]) == (
        "AC",
        50,
        80,
    )


def test_consumption_from_driving():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    # 100 km on 20 % of the capacity.
    drive(tracker, 300, 80, 60, 1000, 1100)

    summary = summarize(tracker)
    assert summary.consumption(summary.weeks["2026-W03"]) == pytest.approx(
        CAPACITY * 0.2, abs=0.05
    )
    assert summary.consumption(summary.months["2026-01"]) == pytest.approx(
        CAPACITY * 0.2, abs=0.05
    )
    assert summary.band_consumption("0_to_10") == pytest.approx(
        CAPACITY * 0.2, abs=0.05
    )
    assert summary.band_consumption("below_0") is None
    assert tracker.used_kwh == pytest.approx(CAPACITY * 0.2, abs=0.01)
    assert tracker.parked_kwh == 0


def test_energy_used_before_the_capacity_is_known_is_kept():
    tracker = VehicleMetrics()
    drive(tracker, 0, 80, 70, 1000, 1050)
    assert tracker.used_kwh == 0  # No capacity yet.
    charge(tracker, 200, 70, 100)
    # The 10 % used earlier is counted once the capacity is known.
    assert tracker.used_kwh == pytest.approx(CAPACITY * 0.1, abs=0.01)


def test_parked_drain_and_jitter():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    tracker.add(Observation(at(400), odometer=2000, soc=80))
    # Jitter nets out; a real drop while parked does not.
    for minute, soc in ((500, 79), (510, 80), (520, 79), (900, 77)):
        tracker.add(Observation(at(minute), soc=soc))

    assert tracker.parked_kwh == pytest.approx(3 / 100 * CAPACITY, abs=0.01)
    assert summarize(tracker).weeks["2026-W03"]["parked"] == 3


def test_a_pause_does_not_split_the_session():
    tracker = VehicleMetrics()
    tracker.add(Observation(at(0), soc=40))
    for minute in (0, 5, 10):
        tracker.add(Observation(at(minute), charge_power=7.0))
    tracker.add(Observation(at(15), charge_power=0.0))  # Paused ...
    for minute in (25, 30, 35):
        tracker.add(Observation(at(minute), charge_power=7.0))  # ... and on.
    tracker.add(Observation(at(120), soc=50))

    assert tracker.sessions == 1


def test_power_blips_are_not_sessions():
    tracker = VehicleMetrics()
    tracker.add(Observation(at(0), charge_power=1.0))
    tracker.add(Observation(at(1), charge_power=0.0))
    tracker.add(Observation(at(120), soc=50))
    assert tracker.sessions == 0


def test_dc_session():
    tracker = VehicleMetrics()
    charge(tracker, 0, 10, 80, power=150.0, minutes=20)
    assert tracker.last_session["type"] == "DC"
    assert summarize(tracker).dc_share() == 100.0


def test_charge_type_reported_by_the_vehicle():
    tracker = VehicleMetrics()
    tracker.add(Observation(at(0), charge_type="DC"))
    charge(tracker, 1, 20, 40, power=20.0, minutes=30)
    assert tracker.last_session["type"] == "DC"


def test_unseen_charge_between_sparse_readings():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)  # So the capacity is known.
    tracker.add(Observation(at(2000), soc=40))
    # 15-minute snapshots missed a whole charge: +30 %.
    tracker.add(Observation(at(3000), soc=70))

    assert tracker.sessions == 2
    assert tracker.charged_kwh == pytest.approx(KWH + 0.30 * CAPACITY, abs=0.05)
    # It is the last charge.
    session = tracker.last_session
    assert session["start"] == at(2000).isoformat()
    assert session["end"] == at(3000).isoformat()
    assert session["energy"] == pytest.approx(0.30 * CAPACITY, abs=0.05)
    assert (session["soc_start"], session["soc_end"]) == (40, 70)
    assert session["peak_power"] is None


def test_unseen_charge_over_several_readings_is_one_session():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    for minute, soc in (
        (2000, 25),
        (2060, 40),
        (2120, 42),
        (2180, 65),
        (2240, 80),
        (2300, 80),
    ):
        tracker.add(Observation(at(minute), soc=soc))
        tracker = VehicleMetrics.from_dict(tracker.to_dict())  # A restart.

    assert tracker.sessions == 2
    session = tracker.last_session
    assert session["start"] == at(2000).isoformat()
    assert session["end"] == at(2240).isoformat()
    assert (session["soc_start"], session["soc_end"]) == (25, 80)
    assert session["energy"] == pytest.approx(0.55 * CAPACITY, abs=0.05)
    # The rise from 40 to 42 is charge, not negative use.
    assert tracker.used_kwh == pytest.approx(0.55 * CAPACITY, abs=0.05)


def test_charge_settling_after_a_session_is_not_regenerated_energy():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 76)
    # The state of charge creeps up a little more after the session.
    tracker.add(Observation(at(170), soc=80))
    assert tracker.sessions == 1
    assert tracker.used_kwh == pytest.approx(0)


def test_too_little_distance_gives_no_consumption():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    drive(tracker, 300, 80, 79, 1000, 1010)
    summary = summarize(tracker)
    assert summary.consumption(summary.weeks["2026-W03"]) is None


def test_weeks_and_months_follow_the_time_zone():
    tracker = VehicleMetrics(ZoneInfo("Pacific/Auckland"))
    tracker.add(Observation(datetime(2026, 1, 31, 12, tzinfo=UTC), temperature=20))
    # 1 February already in New Zealand.
    assert list(tracker.months) == ["2026-02"]


def test_readings_out_of_order_are_ignored():
    tracker = VehicleMetrics()
    tracker.add(Observation(at(10), odometer=1000))
    tracker.add(Observation(at(5), odometer=900))
    assert tracker.last_time == at(10)


def test_hours_are_recorded_for_statistics():
    tracker = VehicleMetrics(record_hours=True)
    charge(tracker, 0, 50, 80)
    hours = sorted(tracker.hours.items())
    # Starting from a zero hour before the first reading.
    assert hours[0] == (datetime(2026, 1, 12, 6, tzinfo=UTC), (0.0, 0.0, 0.0, 0))
    assert hours[1][0] == datetime(2026, 1, 12, 7, tzinfo=UTC)
    charged, _used, _parked, sessions = hours[-1][1]
    assert charged == pytest.approx(KWH)
    assert sessions == 1


def test_stored_and_restored():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    drive(tracker, 300, 80, 60, 1000, 1100)
    tracker.add(Observation(at(400), charge_power=11.0))  # A session under way.

    restored = VehicleMetrics.from_dict(tracker.to_dict())
    assert restored.to_dict() == tracker.to_dict()

    # And it carries on where it left off.
    for minute in range(405, 525, 5):
        restored.add(Observation(at(minute), charge_power=11.0))
    restored.add(Observation(at(600), soc=90))
    assert restored.sessions == 2


def test_summary_combines_separate_periods():
    history, live = VehicleMetrics(), VehicleMetrics()
    charge(history, 0, 50, 80)
    drive(history, 300, 80, 60, 1000, 1100)
    live.add(Observation(at(10_000), odometer=5000, soc=60))
    live.add(Observation(at(10_060), odometer=5100, soc=40))

    summary = summarize(history, live)
    assert summary.capacity == pytest.approx(CAPACITY, abs=0.05)
    assert summary.weeks["2026-W03"]["km"] == 100
    assert summary.weeks["2026-W04"]["km"] == 100
    assert summary.sessions == 1
    table = summary.table(summary.weeks, 1)
    assert list(table) == ["2026-W04"]
    assert table["2026-W04"]["consumption"] == pytest.approx(CAPACITY * 0.2, abs=0.05)


def test_capacity_trend_needs_enough_sessions():
    tracker = VehicleMetrics()
    for day in range(3):
        charge(tracker, day * 1440, 50, 80)
    tracker.add(Observation(START + timedelta(days=40), soc=50))
    charge(tracker, 40 * 1440 + 10, 50, 80)
    # January has three estimates; February only one, so it is left out.
    assert summarize(tracker).capacity_by_month == {"2026-01": round(CAPACITY, 1)}


# -- patterns from a real ID.7 export ----------------------------------------


def bursts(charging, apart=50):
    """Charge steadily, but report in bursts far apart."""
    tracker = VehicleMetrics()
    tracker.add(Observation(at(0), soc=30))
    for burst in range(3):
        for minute in (0, 2, 4):
            tracker.add(
                Observation(
                    at(burst * apart + minute), charge_power=9.0, charging=charging
                )
            )
    end = 3 * apart + 10
    tracker.add(
        Observation(at(end), soc=50, charge_power=0.0, charging=charging and False)
    )
    tracker.add(Observation(at(end + 140), soc=50))
    return tracker


def test_bursts_while_the_vehicle_says_charging_are_one_session():
    tracker = bursts(True)
    assert tracker.sessions == 1
    # 9 kW from the first report to the last at 9 kW, gaps included.
    assert tracker.charged_kwh == pytest.approx(9 * 104 / 60)

    # Without the vehicle's word, the gaps end the session.
    without = bursts(None)
    assert without.sessions == 3
    assert without.charged_kwh == pytest.approx(3 * 9 * 4 / 60)


def with_capacity(kwh=80.0):
    return VehicleMetrics(capacity=lambda: kwh)


def test_a_charge_that_ends_in_a_gap_is_topped_up():
    tracker = with_capacity()
    tracker.add(Observation(at(0), soc=40, charge_power=10.0, charging=True))
    tracker.add(Observation(at(60), soc=52, charge_power=10.0, charging=True))
    # Two hours later it is done; when it stopped was not reported.
    tracker.add(Observation(at(179), soc=75, charge_power=0.0, charging=False))
    assert tracker.charged_kwh == pytest.approx(10)
    tracker.add(Observation(at(240), soc=75))

    assert tracker.sessions == 1
    assert tracker.charged_kwh == pytest.approx(80 * 0.35)
    assert tracker.used_kwh == 0
    session = tracker.last_session
    assert (session["energy"], session["soc_start"], session["soc_end"]) == (28, 40, 75)
    # Of the part whose power was seen.
    assert session["average_power"] == 10.0
    assert sum(b["charged"] for b in tracker.weeks.values()) == pytest.approx(28)
    # Sessions with holes still say nothing about the capacity.
    assert not tracker.capacity_estimates
    assert not tracker.rough_estimates


def test_a_charge_with_one_power_reading_is_a_session():
    tracker = with_capacity()
    tracker.add(Observation(at(0), soc=58, charge_power=9.8, charging=True))
    tracker.add(Observation(at(50), soc=68))
    tracker.add(Observation(at(100), soc=78, charge_power=0.0, charging=False))
    tracker.add(Observation(at(160), soc=71, odometer=1000))
    assert tracker.sessions == 1
    assert tracker.charged_kwh == pytest.approx(80 * 0.2)
    assert tracker.last_session["average_power"] is None


def test_a_rise_first_seen_after_the_session_is_counted_once():
    for charging in (None, True):
        tracker = with_capacity()
        tracker.add(Observation(at(0), soc=40, charge_power=10.0, charging=charging))
        tracker.add(Observation(at(15), charge_power=10.0, charging=charging))
        # Reports stop, past the end of the session.
        tracker.add(Observation(at(134), soc=60, charging=charging))
        tracker.add(Observation(at(300), soc=60, charge_power=0.0, charging=False))
        assert tracker.sessions == 1
        assert tracker.charged_kwh == pytest.approx(80 * 0.2)


def test_a_blip_followed_by_a_gap_is_an_unseen_charge():
    tracker = with_capacity()
    tracker.add(Observation(at(0), soc=40, charge_power=10.0))
    tracker.add(Observation(at(100), soc=60))
    assert tracker.sessions == 1
    assert tracker.charged_kwh == pytest.approx(80 * 0.2)


def test_a_session_without_holes_is_not_topped_up():
    tracker = with_capacity(200.0)
    charge(tracker, 0, 50, 80)
    assert tracker.charged_kwh == pytest.approx(KWH)


def test_rounding_of_the_state_of_charge_is_not_topped_up():
    tracker = with_capacity()
    tracker.add(Observation(at(0), soc=40, charge_power=10.0, charging=True))
    tracker.add(Observation(at(60), soc=53, charge_power=10.0, charging=True))
    tracker.add(Observation(at(65), soc=53, charge_power=0.0, charging=False))
    tracker.add(Observation(at(120), soc=53))
    assert tracker.charged_kwh == pytest.approx(10 + 5 * 5 / 60)


def test_a_top_up_after_a_restart():
    tracker = with_capacity()
    tracker.add(Observation(at(0), soc=40, charge_power=10.0, charging=True))
    tracker.add(Observation(at(60), soc=52, charge_power=10.0, charging=True))
    restored = VehicleMetrics.from_dict(tracker.to_dict(), capacity=lambda: 80.0)
    restored.add(Observation(at(179), soc=75, charge_power=0.0, charging=False))
    restored.add(Observation(at(240), soc=75))
    assert restored.charged_kwh == pytest.approx(28)


def test_an_outage_is_not_charged_through():
    tracker = bursts(True, apart=24 * 60)
    assert tracker.charged_kwh == pytest.approx(3 * 9 * 4 / 60)


def test_a_drop_reported_before_the_odometer_is_driving():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    tracker.add(Observation(at(400), soc=80, odometer=1000))
    tracker.add(Observation(at(460), soc=70))
    assert tracker.parked_kwh == pytest.approx(0.1 * CAPACITY, abs=0.01)

    # The trip's odometer report arrives five minutes after the drop.
    tracker = VehicleMetrics.from_dict(tracker.to_dict())
    tracker.add(Observation(at(465), odometer=1050))
    assert tracker.parked_kwh == pytest.approx(0)
    assert tracker.used_kwh == pytest.approx(0.1 * CAPACITY, abs=0.01)
    assert tracker.months["2026-01"]["drive"] == 10
    assert tracker.months["2026-01"]["parked"] == 0
    assert tracker.bands["0_to_10"]["drive"] == 10

    # 40 minutes after a drop it is a new trip; the drop stays parked.
    tracker.add(Observation(at(470), soc=70))
    tracker.add(Observation(at(600), soc=68))
    tracker.add(Observation(at(640), odometer=1060))
    assert tracker.parked_kwh == pytest.approx(0.02 * CAPACITY, abs=0.01)


def test_a_late_odometer_before_the_capacity_is_known():
    tracker = VehicleMetrics()
    tracker.add(Observation(at(0), soc=80, odometer=1000))
    tracker.add(Observation(at(60), soc=70))
    tracker.add(Observation(at(65), odometer=1050))
    charge(tracker, 200, 70, 100)
    assert tracker.parked_kwh == 0
    assert tracker.used_kwh == pytest.approx(0.1 * CAPACITY, abs=0.01)


def test_a_drop_while_plugged_in_is_consumption_but_not_parked_use():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    tracker.add(Observation(at(400), soc=80, plugged_in=True))
    tracker.add(Observation(at(500), soc=76))
    assert tracker.parked_kwh == 0
    assert tracker.used_kwh == pytest.approx(0.04 * CAPACITY, abs=0.01)


def test_the_charge_coming_back_after_a_cold_drive_is_the_drive_s():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    drive(tracker, 600, 80, 60, 1000, 1100, temperature=-5.0)
    # Parked, warmer: a point lost, then three back with no charging.
    tracker.add(Observation(at(700), soc=59, temperature=2.0))
    tracker = VehicleMetrics.from_dict(tracker.to_dict())
    tracker.add(Observation(at(820), soc=62))

    # The first point back is the one lost while parked; the rest the trip
    # used less, in the cold it drove in.
    assert tracker.parked_kwh == pytest.approx(0)
    assert tracker.months["2026-01"]["parked"] == 0
    assert tracker.months["2026-01"]["drive"] == 18
    assert tracker.bands["below_0"]["drive"] == 18
    assert "0_to_10" not in tracker.bands
    assert tracker.used_kwh == pytest.approx(0.18 * CAPACITY, abs=0.01)

    # Use while parked after that is parked use again.
    tracker.add(Observation(at(1400), soc=60))
    assert tracker.parked_kwh == pytest.approx(0.02 * CAPACITY, abs=0.01)


def test_a_rise_after_a_charge_is_not_the_drive_s():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    drive(tracker, 600, 80, 60, 1000, 1100)
    charge(tracker, 800, 60, 90)
    tracker.add(Observation(at(1400), soc=91))

    assert tracker.months["2026-01"]["drive"] == 20
    assert tracker.months["2026-01"]["parked"] == -1


def test_slow_and_dc_sessions_only_count_without_better_ones():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80, power=3.0, minutes=480)
    charge(tracker, 1440, 10, 80, power=150.0, minutes=20)
    assert tracker.capacity_estimates == []
    # All there is, as for a plug-in hybrid: better than no figures.
    assert tracker.own_capacity is not None
    assert summarize(tracker).capacity == tracker.own_capacity

    charge(tracker, 2880, 50, 80)
    assert tracker.own_capacity == round(CAPACITY, 1)
    assert summarize(tracker).capacity == round(CAPACITY, 1)


def test_reported_capacity_when_power_is_reported_too_rarely():
    tracker = VehicleMetrics()
    tracker.add(Observation(at(0), soc=40, charge_power=10.0, charging=True))
    tracker.add(Observation(at(75), soc=56, charge_power=10.0, charging=True))
    tracker.add(Observation(at(150), soc=73, charge_power=10.0, charging=True))
    tracker.add(Observation(at(160), soc=73, charge_power=0.0, charging=False))
    drive(tracker, 300, 73, 53, 1000, 1100)
    assert tracker.sessions == 1
    assert tracker.own_capacity is None
    assert tracker.used_kwh == 0

    # The charge used before it was known is booked once it is.
    tracker.add(Observation(at(400), full_energy=75.8))
    assert tracker.own_capacity == 75.8
    assert tracker.used_kwh == pytest.approx(75.8 * 0.2)
    summary = summarize(tracker)
    assert summary.capacity == 75.8
    assert summary.consumption(summary.weeks["2026-W03"]) == pytest.approx(
        75.8 * 0.2, abs=0.05
    )
    # It is not an estimate, so it does not make a trend.
    assert summary.capacity_by_month == {}


def test_reported_capacity_ranks_between_good_and_rough_estimates():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80, power=3.0, minutes=480)
    assert tracker.rough_estimates
    tracker.add(Observation(at(600), full_energy=75.8))
    assert summarize(tracker).capacity == tracker.own_capacity == 75.8

    charge(tracker, 1000, 50, 80)
    assert tracker.own_capacity == pytest.approx(CAPACITY, abs=0.05)
    assert summarize(tracker).capacity == tracker.own_capacity


def test_reported_capacity_keeps_the_newest_and_is_stored():
    tracker = VehicleMetrics()
    tracker.add(Observation(at(60), soc=50))
    # Fed again at start-up: older than the last reading, but the only one.
    tracker.add(Observation(at(0), full_energy=75.8))
    assert tracker.own_capacity == 75.8
    tracker.add(Observation(at(120), full_energy=75.2))
    tracker.add(Observation(at(30), full_energy=76.0))
    assert tracker.own_capacity == 75.2

    restored = VehicleMetrics.from_dict(tracker.to_dict())
    assert restored.reported_capacity == (at(120), 75.2)


def test_capacity_is_the_median_of_the_last_six_months():
    tracker = VehicleMetrics()
    charge(tracker, 0, 50, 80)
    # 200 days later, the same energy for 20 points: a larger estimate.
    charge(tracker, 200 * 1440, 60, 80)
    assert len(tracker.capacity_estimates) == 2
    assert tracker.own_capacity == round(KWH / 20 * 100, 1)
    assert summarize(tracker).capacity == tracker.own_capacity


def test_state_stored_by_version_0_3_still_loads():
    tracker = VehicleMetrics()
    tracker.add(Observation(at(0), soc=50))
    for minute in range(0, 121, 5):
        tracker.add(Observation(at(minute), charge_power=11.0))
    tracker.add(Observation(at(155), temperature=5.0))  # Settling.
    stored = tracker.to_dict()
    for key in (
        "car_charging",
        "plugged_in",
        "parked_drops",
        "rough_estimates",
        "parked_since",
    ):
        del stored[key]
    del stored["reported_capacity"]
    for key in ("hours", "dc"):
        del stored["settling"][key]

    restored = VehicleMetrics.from_dict(stored)
    restored.add(Observation(at(160), soc=80))
    assert restored.own_capacity == pytest.approx(22 / 30 * 100, abs=0.05)


@pytest.mark.parametrize(
    ("state", "charging"),
    [
        ("charge_state_charging", True),
        ("charge_state_charging_hv_battery", True),
        ("charge_state_conservation_charging", True),
        ("charge_state_ready_for_charging", False),
        ("charge_state_not_ready_for_charging", False),
        ("charge_state_discharging", False),
        (
            "charge_state_charge_purpose_reached_and_not_conservation_charging",
            False,
        ),
        ("charge_state_charging_error", False),
        ("charging", True),
        ("conservationcharging", True),
        ("completed", False),
        (None, None),
    ],
)
def test_states_that_mean_charging(state, charging):
    assert is_charging(state) is charging


@pytest.mark.parametrize(
    ("plug", "state", "plugged_in"),
    [
        ("connected", None, True),
        ("disconnected", "charging", False),
        (None, "charge_state_ready_for_charging", True),
        (None, "charge_state_not_ready_for_charging", None),
        (
            None,
            "charge_state_charge_purpose_reached_and_not_conservation_charging",
            True,
        ),
        (None, None, None),
    ],
)
def test_plugged_in(plug, state, plugged_in):
    assert is_plugged_in(plug, state) is plugged_in
