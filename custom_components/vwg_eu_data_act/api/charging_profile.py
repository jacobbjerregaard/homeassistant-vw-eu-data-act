"""Which charging profile is in use, and the charge limit it sets.

``settings.target_soc`` keeps the vehicle's own charge limit while a charging
profile with another one is active. The profiles' limits are delivered, and
the charge mode says that a profile is active, but nothing says which. It
shows in how the vehicle charges: the power and the time remaining give the
level it is charging to, and a finished charge stopped at the limit.

Tried on 13 months of an ID.7's AC charges: rounded to the nearest 10, the
level worked out this way was where the charge stopped for 177 of 180.
"""

from __future__ import annotations

import re

from .dataset import Dataset, Value
from .metrics import is_charging

_CHARGE_MODE = (
    "charging_state_report.charge_mode",
    "45410f9e-b068-3dc7-9afb-238a2ef7454e",
)
_PROFILE_MODES = frozenset(
    {"CHARGE_MODE_IMMEDIATELY_PROFILE", "CHARGE_MODE_EXTENDED_PROFILE"}
)
#: The profiles' limits are delivered under the data dictionary's key with the
#: profile's index added, such as ``3974d399-7d2c-35f6-b050-10cf4471980a_1``.
_TARGET_KEY_RE = re.compile(r"3974d399-7d2c-35f6-b050-10cf4471980a(_\d+)?")

_CHARGING_STATE = (
    "charging_state_report.current_charge_state",
    "a08cca2b-ed42-37bc-b160-d015ce205d3d",
)
#: The state of charge from the same report as the power and time remaining.
_REPORTED_SOC = (
    "battery_state_report.soc",
    "506cb83e-f99f-3af3-bbeb-0429b69a78d9",
)
_CHARGE_POWER = (
    "battery_state_report.charge_power",
    "c8cb205f-01c6-3c81-bda1-059b99ae6515",
)
_TIME_REMAINING = (
    "battery_state_report.remaining_charging_time_complete",
    "7405c11f-4d20-36d2-8381-18364aa1f444",
)

#: How far, in percentage points, from a profile's limit a level can be to be
#: taken for it. The limits are set in steps of 10.
_ESTIMATE_TOLERANCE = 4.0
_FINISHED_TOLERANCE = 1.0


def _number(value: Value) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def charge_type(dataset: Dataset) -> str | None:
    """Return "AC" or "DC", when the vehicle says how it charges."""
    for name in ("charging_state_report.charge_type", "charge_type"):
        raw = dataset.value(name)
        if isinstance(raw, str):
            text = raw.upper()
            return "DC" if "DC" in text else "AC" if "AC" in text else None
    return None


def is_profile_active(dataset: Dataset) -> bool | None:
    """Whether the vehicle uses a charging profile, when it says."""
    mode = dataset.value(*_CHARGE_MODE)
    return mode.upper() in _PROFILE_MODES if isinstance(mode, str) else None


def profile_targets(dataset: Dataset) -> dict[str, int | float]:
    """Return each charging profile's charge limit, by the limit's key."""
    targets: dict[str, int | float] = {}
    for key, point in dataset.points.items():
        if _TARGET_KEY_RE.fullmatch(key):
            target = _number(point.value)
            if target is not None and 1 <= target <= 100:
                targets[key] = target
    return targets


def active_profile_target(dataset: Dataset, profile: str | None) -> int | float | None:
    """Return the charge limit of the profile in use, if one is and it is known.

    :param profile: The profile found by :func:`find_active_profile`.
    """
    if not is_profile_active(dataset):
        return None
    targets = profile_targets(dataset)
    if profile in targets:
        return targets[profile]
    # Whichever is active, when they all have the same limit.
    limits = set(targets.values())
    return limits.pop() if len(limits) == 1 else None


def find_active_profile(
    state: Dataset, latest: Dataset, previous: str | None, capacity: float | None
) -> str | None:
    """Return the key of the active profile's charge limit, if it is known.

    :param state: Every dataset so far merged, ``latest`` included.
    :param latest: The dataset just delivered, on its own: the merged state
        can hold a power and a level from different times.
    :param previous: The profile found before, kept while nothing says
        otherwise.
    :param capacity: The battery's size in kWh.
    """
    active = is_profile_active(state)
    if active is False:
        return None
    targets = profile_targets(state)
    if active is None or not targets:
        # After a restart the state is built up again from the newest
        # datasets, and a parked vehicle's leave these out.
        return previous
    known = previous if previous in targets else None
    limit = _limit_in_use(latest, set(targets.values()), capacity)
    # Of profiles with the same limit, the one found before.
    if limit is None or (known is not None and targets[known] == limit):
        return known
    return min(key for key, target in targets.items() if target == limit)


def _limit_in_use(
    dataset: Dataset, limits: set[int | float], capacity: float | None
) -> int | float | None:
    """Return the limit a dataset shows the vehicle charging to, if clear.

    A charge that has just finished shows it too.
    """
    level = _number(dataset.value(*_REPORTED_SOC, by_name=False))
    state = dataset.value(*_CHARGING_STATE)
    if level is None or not isinstance(state, str):
        return None
    state = state.lower()
    if "charge_purpose_reached" in state:
        return _closest(limits, level, _FINISHED_TOLERANCE)
    # A DC charge slows down along the way, so its power now says little.
    if not is_charging(state) or charge_type(dataset) == "DC":
        return None
    power = _number(dataset.value(*_CHARGE_POWER))
    remaining = _number(dataset.value(*_TIME_REMAINING))
    if not capacity or not power or not remaining or min(power, remaining) < 0:
        return None
    ahead = {limit for limit in limits if limit >= level - _FINISHED_TOLERANCE}
    estimate = level + power * remaining / 3600 / capacity * 100
    return _closest(ahead, estimate, _ESTIMATE_TOLERANCE)


def _closest(
    limits: set[int | float], level: float, tolerance: float
) -> int | float | None:
    """Return the limit nearest to ``level``, if within ``tolerance``."""
    limit = min(limits, key=lambda limit: abs(limit - level), default=None)
    return limit if limit is not None and abs(limit - level) <= tolerance else None
