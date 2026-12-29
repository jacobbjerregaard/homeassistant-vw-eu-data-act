"""Tests for working out which charging profile is in use."""

import pytest
from euda_api.charging_profile import (
    active_profile_target,
    charge_type,
    find_active_profile,
    is_profile_active,
    profile_targets,
)
from euda_api.dataset import Dataset

PROFILE = "3974d399-7d2c-35f6-b050-10cf4471980a"
IMMEDIATE = "CHARGE_MODE_IMMEDIATELY_PROFILE"
CHARGING = "CHARGE_STATE_CHARGING"
FINISHED = "CHARGE_STATE_CHARGE_PURPOSE_REACHED_AND_NOT_CONSERVATION_CHARGING"
NOT_READY = "CHARGE_STATE_NOT_READY_FOR_CHARGING"


def dataset(*points):
    return Dataset.from_json(
        {
            "Data": [
                {"key": key, "dataFieldName": name, "value": str(value)}
                for key, name, value in points
            ]
        }
    )


def settings(targets, mode=IMMEDIATE):
    """The vehicle's own limit of 80, and the profiles' limits by index."""
    points = [("b3b04f31-b10e-38aa-b8ad-c0da7c06caea", "settings.target_soc", 80)]
    if mode is not None:
        points.append(
            (
                "45410f9e-b068-3dc7-9afb-238a2ef7454e",
                "charging_state_report.charge_mode",
                mode,
            )
        )
    points.extend(
        (
            f"{PROFILE}_{index}",
            f"profile_state_report.profiles.[{index}].target_soc",
            target,
        )
        for index, target in targets.items()
    )
    return dataset(*points)


def report(soc, state=CHARGING, power=0.0, minutes=0, kind="CHARGE_TYPE_AC"):
    """What a dataset says about a charge."""
    return dataset(
        ("506cb83e-f99f-3af3-bbeb-0429b69a78d9", "battery_state_report.soc", soc),
        (
            "c8cb205f-01c6-3c81-bda1-059b99ae6515",
            "battery_state_report.charge_power",
            power,
        ),
        (
            "7405c11f-4d20-36d2-8381-18364aa1f444",
            "battery_state_report.remaining_charging_time_complete",
            f"{minutes * 60}s",
        ),
        (
            "a08cca2b-ed42-37bc-b160-d015ce205d3d",
            "charging_state_report.current_charge_state",
            state,
        ),
        (
            "a5fa0f82-e717-36ec-a1d7-ed05b47295f8",
            "charging_state_report.charge_type",
            kind,
        ),
    )


def found(latest, targets=None, previous=None, capacity=75):
    """The index of the profile found, with limits of 80 and 90 by default."""
    state = settings({0: 80, 1: 90} if targets is None else targets)
    if previous is not None:
        previous = f"{PROFILE}_{previous}"
    key = find_active_profile(state.merged_with(latest), latest, previous, capacity)
    return None if key is None else int(key.removeprefix(f"{PROFILE}_"))


@pytest.mark.parametrize("mode", [IMMEDIATE, "CHARGE_MODE_EXTENDED_PROFILE"])
def test_a_profiles_limit_counts_while_one_is_active(mode):
    state = settings({1: 90}, mode)
    assert is_profile_active(state) is True
    assert active_profile_target(state, None) == 90


@pytest.mark.parametrize(
    ("mode", "active"),
    [
        ("CHARGE_MODE_IMMEDIATELY_DEFAULT", False),
        ("CHARGE_MODE_IMMEDIATELY_STOPPED", False),
        ("", None),
        (None, None),
    ],
)
def test_no_limit_without_an_active_profile(mode, active):
    state = settings({1: 90}, mode)
    assert is_profile_active(state) is active
    assert active_profile_target(state, f"{PROFILE}_1") is None


def test_different_limits_need_the_active_profile():
    state = settings({0: 70, 1: 90})
    assert active_profile_target(state, None) is None
    assert active_profile_target(state, f"{PROFILE}_0") == 70
    assert active_profile_target(state, f"{PROFILE}_1") == 90
    assert active_profile_target(state, f"{PROFILE}_4") is None


def test_values_that_are_not_levels_are_left_out():
    assert profile_targets(settings({})) == {}
    assert profile_targets(settings({0: 65535, 1: 90, 2: "true", 3: 0})) == {
        f"{PROFILE}_1": 90
    }
    # Another field's key that only starts the same way.
    assert profile_targets(dataset((f"{PROFILE}_1_x", "other", 90))) == {}


def test_power_and_time_remaining_show_the_profile():
    # 38 % and 32.5 kWh to go is 81 %; with 40 kWh it is 91 %.
    assert found(report(38, power=10, minutes=195)) == 0
    assert found(report(38, power=10, minutes=240)) == 1


@pytest.mark.parametrize(
    ("latest", "capacity"),
    [
        pytest.param(report(38, power=10, minutes=212), 75, id="85 % is neither"),
        pytest.param(report(38, power=10, minutes=195), None, id="no capacity"),
        pytest.param(
            report(38, power=10, minutes=195, kind="CHARGE_TYPE_DC"), 75, id="DC"
        ),
        pytest.param(report(80), 75, id="no power"),
        pytest.param(report(83, power=1, minutes=5), 75, id="past 80, far from 90"),
        pytest.param(report(38, power=-1, minutes=195), 75, id="negative power"),
        pytest.param(dataset(), 75, id="nothing about charging"),
    ],
)
def test_unclear_charges_show_no_profile(latest, capacity):
    assert found(latest, capacity=capacity) is None


def test_a_finished_charge_shows_the_profile():
    assert found(report(80, FINISHED)) == 0
    assert found(report(90, FINISHED)) == 1
    assert found(report(85, FINISHED)) is None
    # Not charged to 80 %, just at it.
    assert found(report(80, NOT_READY)) is None


def test_the_profile_is_kept_until_something_else_shows():
    assert found(report(60, NOT_READY), previous=1) == 1
    assert found(report(38, power=10, minutes=195), previous=1) == 0
    # The profile was deleted.
    assert found(report(60, NOT_READY), targets={0: 80}, previous=1) is None
    # Of two with the same limit, the one found before.
    assert found(report(90, FINISHED), targets={0: 90, 1: 90}, previous=1) == 1
    assert found(report(90, FINISHED), targets={0: 90, 1: 90}) == 0


def test_the_profile_is_forgotten_when_none_is_active():
    state = settings({0: 80, 1: 90}, "CHARGE_MODE_IMMEDIATELY_DEFAULT")
    assert find_active_profile(state, state, f"{PROFILE}_1", 75) is None


def test_the_profile_is_kept_while_the_state_is_incomplete():
    # After a restart, with only a parked vehicle's datasets so far.
    known = f"{PROFILE}_1"
    parked = report(60, NOT_READY)
    assert find_active_profile(parked, parked, known, 75) == known
    for state in (settings({0: 80, 1: 90}, mode=None), settings({})):
        assert find_active_profile(state, parked, known, 75) == known


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("CHARGE_TYPE_AC", "AC"), ("CHARGE_TYPE_DC", "DC"), ("CHARGE_TYPE_OFF", None)],
)
def test_charge_type(raw, expected):
    assert charge_type(report(50, kind=raw)) == expected
    assert charge_type(dataset(("x", "charge_type", raw))) == expected


def test_charge_type_unknown():
    assert charge_type(dataset()) is None
