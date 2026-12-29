"""Figures calculated from a vehicle's readings over time.

The portal reports raw readings: state of charge, odometer, charging power,
outside temperature. This module turns a time-ordered stream of them into the
figures an owner actually asks about:

* energy charged into the battery, and energy used from it;
* consumption (kWh/100 km) per week and per month;
* the battery's usable capacity, estimated from charging sessions;
* energy used while parked (preconditioning, standby);
* consumption per outside temperature band;
* charging sessions: count, energy, average and peak power, AC or DC.

All energy figures are battery-side. What the charger draws from the grid is
higher by the charging losses, which the data does not show.

State of charge is reported in whole percent and jitters, so energy used is
taken from the *net* change between readings: counting only the drops
overstates it by about a fifth. It is converted to kWh with the estimated
capacity, which comes from the charging sessions: energy integrated from the
charging power, divided by the percentage gained. Until there is a good estimate,
the battery's energy content as the vehicle reports it is used, if it does.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

#: Charging power readings further apart than this are not integrated.
INTEGRATION_GAP = timedelta(minutes=20)
#: A pause in charging longer than this ends the session.
SESSION_GAP = timedelta(minutes=30)
#: A session must add this much charge to estimate the capacity from it.
CAPACITY_MIN_GAIN = 20.0
#: ... and have no hole in its power readings longer than this. One-off
#: exports report power every 5 to 10 minutes while charging, the continuous
#: feed every 15; allowing up to 20 minutes barely moves the estimates of a
#: real vehicle's history (a median of 76.3 kWh rather than 75.2).
CAPACITY_MAX_GAP = INTEGRATION_GAP
#: After a session, the state of charge takes a while to settle; the first
#: reading within this time is taken as the charge it ended at.
SETTLE_TIME = timedelta(hours=2)
#: Sessions adding less than this are power blips, not charging.
MIN_SESSION_KWH = 0.5
#: A rise of more than this many percent between two readings, with no
#: charging power seen and no session just ended, is a charge the readings
#: missed, as can happen with the continuous feed's 15-minute snapshots.
UNSEEN_CHARGE = 3.0
#: A session with holes in its power readings is topped up to what the state of
#: charge gained when it falls short by more than this many percent of the
#: battery; less is within the rounding of the state of charge.
TOP_UP_MIN = 1.0
#: While the vehicle says it is charging, gaps in its reports up to this long
#: are charged through: it often reports in bursts some 48 minutes apart while
#: charging steadily. Longer ones can be an outage that hides a whole trip.
CHARGING_GAP = timedelta(hours=2)
#: The current capacity is the median of the estimates from this long before
#: the newest one. Single estimates are noisy (whole-percent state of charge,
#: whole-kW AC power), so it takes many.
CAPACITY_WINDOW = timedelta(days=182)
#: Capacity is estimated from AC sessions averaging at least this many kW. The
#: vehicle reports AC power in whole kW, which understates low-power charging
#: badly: a real ID.7 history gave 63 kWh from sessions under 4 kW and 73 kWh
#: from 9-11 kW ones. Those and DC sessions only count while there are no
#: better ones, as for a plug-in hybrid that never charges faster.
CAPACITY_MIN_POWER = 6.0
#: Capacity estimates kept, for the trend.
CAPACITY_HISTORY = 400
#: A drop booked as parked becomes driving when the odometer moves within this
#: long after it: the odometer is reported separately and can arrive after the
#: state of charge that dropped on the same trip.
LATE_ODOMETER = timedelta(minutes=15)
#: A month needs this many estimates to appear in the capacity trend.
CAPACITY_MONTH_MIN = 3
#: Weeks and months need this much driving before consumption is given.
MIN_DISTANCE_KM = 20.0
#: AC charging stops at 22 kW; anything above is DC fast charging.
AC_LIMIT_KW = 22.0

#: Outside temperature bands for consumption, as (key, upper bound in °C).
TEMPERATURE_BANDS: tuple[tuple[str, float], ...] = (
    ("below_0", 0.0),
    ("0_to_10", 10.0),
    ("10_to_20", 20.0),
    ("above_20", float("inf")),
)


@dataclass(frozen=True, slots=True)
class Observation:
    """Readings taken at one moment; any of them may be missing."""

    time: datetime
    soc: float | None = None
    odometer: float | None = None
    charge_power: float | None = None
    #: "AC" or "DC", when the vehicle says.
    charge_type: str | None = None
    temperature: float | None = None
    #: Whether the vehicle says it is charging, when it says.
    charging: bool | None = None
    #: Whether a charging cable is plugged in, when the vehicle says.
    plugged_in: bool | None = None
    #: The energy a full battery holds, in kWh, when the vehicle says.
    full_energy: float | None = None


#: The charge state report's values that mean charging, without their
#: ``charge_state_`` prefix, and the plain ``charging_state`` field's. Listed
#: rather than matched by ending: the state when the charge is done,
#: ``..._purpose_reached_and_not_conservation_charging``, ends the same way.
_CHARGING_STATES = frozenset(
    {
        "charging",
        "charging_hv_battery",
        "conservation_charging",
        "conservationcharging",
    }
)


def is_charging(charging_state: str | None) -> bool | None:
    """Whether a charging state, in lower case, means charging right now."""
    if charging_state is None:
        return None
    return charging_state.removeprefix("charge_state_") in _CHARGING_STATES


def is_plugged_in(plug_state: str | None, charging_state: str | None) -> bool | None:
    """Whether a cable is plugged in, going by the plug or the charging state."""
    if plug_state is not None:
        return plug_state == "connected" or (
            plug_state.endswith("_connected")
            and not plug_state.endswith("not_connected")
        )
    if charging_state is None:
        return None
    state = charging_state.removeprefix("charge_state_")
    if (
        is_charging(state)
        or state == "ready_for_charging"
        or state.startswith("charge_purpose_reached")
    ):
        return True
    return None


def _current_capacity(estimates: list[tuple[datetime, float]]) -> float | None:
    """Return the median of the estimates within the window of the newest."""
    if not estimates:
        return None
    newest = max(when for when, _kwh in estimates)
    return round(
        statistics.median(
            kwh for when, kwh in estimates if newest - when <= CAPACITY_WINDOW
        ),
        1,
    )


def _best_capacity(
    estimates: list[tuple[datetime, float]],
    reported: tuple[datetime, float] | None,
    rough: list[tuple[datetime, float]],
) -> float | None:
    """Return the capacity from the best source there is.

    Good estimates come first, as they are measured. What the vehicle reports
    beats the rough ones, which read low.
    """
    if not estimates and reported is not None:
        return round(reported[1], 1)
    return _current_capacity(estimates or rough)


def _band(temperature: float | None) -> str | None:
    if temperature is None:
        return None
    return next(key for key, upper in TEMPERATURE_BANDS if temperature < upper)


def _new_bucket() -> dict[str, float]:
    return {
        "km": 0.0,
        "drive": 0.0,
        "parked": 0.0,
        "charged": 0.0,
        "dc": 0.0,
        "temp_sum": 0.0,
        "temp_n": 0.0,
    }


class VehicleMetrics:
    """Accumulates figures from observations fed to it in time order.

    ``drive`` and ``parked`` are percentage points of charge used; they are
    converted to kWh when reported, with the capacity estimate of that time.
    Energy totals meant for sensors (``charged_kwh``, ``used_kwh`` and
    ``parked_kwh``) are converted as they accrue, so they never jump when the
    estimate moves.
    """

    def __init__(
        self,
        tz: tzinfo = UTC,
        *,
        capacity: Callable[[], float | None] | None = None,
        record_hours: bool = False,
    ) -> None:
        """Start empty.

        :param tz: Time zone weeks and months are counted in.
        :param capacity: Where to get the capacity for converting charge
            used to kWh. Defaults to this tracker's own estimate.
        :param record_hours: Keep the running totals at the end of every
            hour, for importing them as statistics.
        """
        self.tz = tz
        self._capacity_source = capacity
        self.record_hours = record_hours

        self.first_time: datetime | None = None
        self.last_time: datetime | None = None
        self.weeks: dict[str, dict[str, float]] = {}
        self.months: dict[str, dict[str, float]] = {}
        self.bands: dict[str, dict[str, float]] = {}
        self.capacity_estimates: list[tuple[datetime, float]] = []
        #: From slow and DC sessions, for when there are no better ones.
        self.rough_estimates: list[tuple[datetime, float]] = []
        #: What the vehicle last said a full battery holds, and when. Some
        #: report the charging power too rarely for any estimate.
        self.reported_capacity: tuple[datetime, float] | None = None

        self.charged_kwh = 0.0
        self.used_kwh = 0.0
        self.parked_kwh = 0.0
        self.sessions = 0
        self.last_session: dict[str, Any] | None = None
        #: Charge used before any capacity was known, in percentage points.
        self._pending_drive = 0.0
        self._pending_parked = 0.0

        self._soc: float | None = None
        self._soc_time: datetime | None = None
        self._odometer: float | None = None
        self._odometer_at_soc: float | None = None
        self._temperature: float | None = None
        self._power: float | None = None
        self._power_time: datetime | None = None
        self._charge_type: str | None = None
        self._session: dict[str, Any] | None = None
        #: A finished session waiting for the settled state of charge.
        self._settling: dict[str, Any] | None = None
        self._last_session_end: datetime | None = None
        #: What the vehicle last said about charging and the cable.
        self._car_charging: bool | None = None
        self._plugged_in: bool | None = None
        #: Recent drops booked as parked, in case the odometer reports the
        #: trip late. ``kwh`` is what each added to ``parked_kwh``, or
        #: ``None`` while it waits in ``_pending_parked``.
        self._parked_drops: list[dict[str, Any]] = []
        #: Charge used while parked since the last trip or charge; whether
        #: it drove since the last charge, and the outside temperature then.
        self._parked_since = 0.0
        self._drove = False
        self._drive_temperature: float | None = None

        #: Running totals at the end of each hour: (charged, used, parked,
        #: sessions), filled only with ``record_hours``.
        self.hours: dict[datetime, tuple[float, float, float, int]] = {}

    # -- feeding -------------------------------------------------------------

    def add_all(self, observations: Iterable[Observation]) -> None:
        """Feed observations, which must be in time order."""
        for observation in observations:
            self.add(observation)

    def add(self, obs: Observation) -> None:
        """Feed one observation; it must not be older than the last one."""
        # Taken from an older observation too: at start-up the newest datasets
        # are fed again, and a parked vehicle may not repeat it for days.
        if obs.full_energy is not None and (
            self.reported_capacity is None or obs.time >= self.reported_capacity[0]
        ):
            self.reported_capacity = (obs.time, obs.full_energy)
            self.convert_pending()
        if self.last_time is not None and obs.time < self.last_time:
            return
        if self.first_time is None:
            self.first_time = obs.time
        self.last_time = obs.time

        # A charging pause longer than this, whatever the reading, ends it.
        if self._session is not None and obs.time - self._session["last"] > (
            CHARGING_GAP if self._car_charging else SESSION_GAP
        ):
            self._end_session(obs.time)
        if (
            self._parked_drops
            and obs.time - self._parked_drops[-1]["time"] > LATE_ODOMETER
        ):
            self._parked_drops = []
        if (
            self._settling is not None
            and obs.time - self._settling["end"] > SETTLE_TIME
        ):
            self._finish_settling(None)

        if obs.temperature is not None:
            self._temperature = obs.temperature
            for bucket in self._buckets(obs.time):
                bucket["temp_sum"] += obs.temperature
                bucket["temp_n"] += 1
        if obs.charge_type in ("AC", "DC"):
            self._charge_type = obs.charge_type
        if obs.odometer is not None:
            self._add_odometer(obs.time, obs.odometer)
        if obs.plugged_in is not None:
            self._plugged_in = obs.plugged_in
        # The charge first: a snapshot that starts a session holds the state
        # of charge it starts from.
        if obs.soc is not None:
            self._add_soc(obs.time, obs.soc)
        if obs.charge_power is not None:
            self._add_power(obs.time, obs.charge_power)
        # Last, so a power reading is judged by what the vehicle said before.
        if obs.charging is not None:
            self._car_charging = obs.charging
        if self.record_hours:
            hour = obs.time.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
            if not self.hours:
                # A zero hour before the first, so statistics show the first
                # hour's change too: they are the difference between hours.
                self.hours[hour - timedelta(hours=1)] = (0.0, 0.0, 0.0, 0)
            self.hours[hour] = (
                self.charged_kwh,
                self.used_kwh,
                self.parked_kwh,
                self.sessions,
            )

    def _buckets(self, when: datetime) -> tuple[dict[str, float], dict[str, float]]:
        local = when.astimezone(self.tz)
        week = local.strftime("%G-W%V")
        month = local.strftime("%Y-%m")
        return (
            self.weeks.setdefault(week, _new_bucket()),
            self.months.setdefault(month, _new_bucket()),
        )

    def _add_odometer(self, when: datetime, odometer: float) -> None:
        if self._odometer is not None and odometer > self._odometer:
            distance = odometer - self._odometer
            for bucket in self._buckets(when):
                bucket["km"] += distance
            if (band := _band(self._temperature)) is not None:
                self.bands.setdefault(band, {"km": 0.0, "drive": 0.0})["km"] += distance
            self._rebook_as_driving()
        if self._odometer is None or odometer >= self._odometer:
            self._odometer = odometer

    def _add_power(self, when: datetime, power: float) -> None:
        previous, previous_time = self._power, self._power_time
        self._power, self._power_time = power, when
        session = self._session

        if power > 0 and session is None:
            session = self._session = {
                "start": when,
                "last": when,
                "kwh": 0.0,
                "peak": power,
                "soc_start": self._soc,
                "max_gap": 0.0,
                "dc": False,
            }
            previous = None  # Nothing before the session is integrated.
            # A rise after the charge is the charge settling, not the battery
            # recovering from a trip.
            self._parked_since = 0.0
            self._drove = False
        if session is None:
            return

        if previous is not None and previous_time is not None:
            gap = when - previous_time
            session["max_gap"] = max(session["max_gap"], gap.total_seconds())
            # Across a longer gap only when the vehicle said it was charging
            # and still charges: then it charged through it.
            charged_through = (
                self._car_charging
                and previous > 0
                and power > 0
                and gap <= CHARGING_GAP
            )
            if charged_through or (
                gap <= INTEGRATION_GAP and (previous > 0 or power > 0)
            ):
                kwh = (previous + power) / 2 * gap.total_seconds() / 3600
                session["kwh"] += kwh
                self._add_charged(when, kwh, dc=session["dc"])
        session["peak"] = max(session["peak"], power)
        if self._charge_type == "DC" or power > AC_LIMIT_KW:
            session["dc"] = True
        # A zero reading is often a pause within the session; it only ends
        # once charging has not resumed for SESSION_GAP.
        if power > 0:
            session["last"] = when

    def _add_charged(self, when: datetime, kwh: float, *, dc: bool) -> None:
        self.charged_kwh += kwh
        for bucket in self._buckets(when):
            bucket["charged"] += kwh
            if dc:
                bucket["dc"] += kwh

    def _missing_energy(
        self, kwh: float, soc_start: float | None, soc_end: float | None
    ) -> float:
        """Return what a session with holes lacks, by the state of charge."""
        capacity = self.capacity
        if capacity is None or soc_start is None or soc_end is None:
            return 0.0
        missing = (soc_end - soc_start) / 100 * capacity - kwh
        return missing if missing > TOP_UP_MIN / 100 * capacity else 0.0

    def _end_session(self, now: datetime) -> None:
        session, self._session = self._session, None
        if session is None:
            return
        self._last_session_end = session["last"]
        # Holes are gaps between power readings, or after the last one when it
        # was not zero: charging may have gone on unseen.
        holes = session["max_gap"] > INTEGRATION_GAP.total_seconds() or (
            self._power is not None
            and self._power > 0
            and self._power_time is not None
            and now - self._power_time > INTEGRATION_GAP
        )
        measured = session["kwh"]
        if holes and (
            missing := self._missing_energy(measured, session["soc_start"], self._soc)
        ):
            session["kwh"] += missing
            # When the charge was last seen; now can be long after it.
            self._add_charged(self._soc_time or now, missing, dc=session["dc"])
        if session["kwh"] < MIN_SESSION_KWH:
            if holes:
                # Nothing seen of it yet: let a rise that follows count as an
                # unseen charge, not as this session settling.
                self._last_session_end = None
            return
        self.sessions += 1
        hours = (session["last"] - session["start"]).total_seconds() / 3600
        self.last_session = {
            "start": session["start"].isoformat(),
            "end": session["last"].isoformat(),
            "energy": round(session["kwh"], 2),
            # Over the time the power was seen, so without what was topped up.
            # At most the peak: the energy includes the ramp down to the reading
            # after the last one above zero, the duration does not.
            "average_power": round(min(measured / hours, session["peak"]), 1)
            if hours > 0 and measured > 0
            else None,
            "peak_power": round(session["peak"], 1),
            "type": "DC" if session["dc"] else "AC",
            "soc_start": session["soc_start"],
            "soc_end": self._soc,
        }
        self._settling = {
            "end": session["last"],
            "kwh": session["kwh"],
            "soc_start": session["soc_start"],
            "soc_last": self._soc,
            "dense": session["max_gap"] <= CAPACITY_MAX_GAP.total_seconds(),
            "holes": holes,
            "hours": hours,
            "dc": session["dc"],
        }
        # A reading taken after charging stopped is the settled charge.
        if self._soc_time is not None and self._soc_time > session["last"]:
            self._finish_settling(self._soc)

    def _add_unseen_charge(
        self,
        start: datetime,
        soc_start: float,
        end: datetime,
        soc_end: float,
    ) -> None:
        """Book a charge seen only in the state of charge rising.

        It becomes the last session, or extends it when the rise goes on from
        there. Without a capacity there is no energy to record it with.
        """
        capacity = self.capacity
        kwh = None if capacity is None else (soc_end - soc_start) / 100 * capacity
        if kwh is not None:
            self._add_charged(end, kwh, dc=False)
        if self._continues_unseen_charge(start):
            assert self.last_session is not None
            self.last_session = {
                **self.last_session,
                "end": end.isoformat(),
                "energy": round(self.last_session["energy"] + (kwh or 0), 2),
                "soc_end": soc_end,
            }
            return
        self.sessions += 1
        if kwh is None:
            return
        self.last_session = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "energy": round(kwh, 2),
            "average_power": None,
            "peak_power": None,
            "type": "AC",
            "soc_start": soc_start,
            "soc_end": soc_end,
        }

    def _continues_unseen_charge(self, since: datetime) -> bool:
        """Whether the last session is an unseen charge that ended at ``since``."""
        return (
            self.last_session is not None
            and self.last_session["peak_power"] is None
            and _from_iso(self.last_session["end"]) == since
        )

    def _finish_settling(self, soc: float | None) -> None:
        """Estimate the capacity from a finished session, if it allows."""
        settling, self._settling = self._settling, None
        if settling is None:
            return
        end = soc if soc is not None else settling["soc_last"]
        # Absent in state stored by earlier versions.
        if settling.get("holes") and self.last_session is not None:
            missing = self._missing_energy(settling["kwh"], settling["soc_start"], end)
            if missing:
                when = self._soc_time or settling["end"]
                self._add_charged(when, missing, dc=settling["dc"])
                self.last_session["energy"] = round(settling["kwh"] + missing, 2)
                self.last_session["soc_end"] = end
        if end is None or settling["soc_start"] is None or not settling["dense"]:
            return
        gain = end - settling["soc_start"]
        if self.last_session is not None:
            self.last_session["soc_end"] = end
        if gain < CAPACITY_MIN_GAIN:
            return
        # Both are absent in state stored by earlier versions.
        hours = settling.get("hours")
        slow = hours is not None and settling["kwh"] < CAPACITY_MIN_POWER * hours
        estimates = (
            self.rough_estimates
            if slow or settling.get("dc")
            else self.capacity_estimates
        )
        estimates.append((settling["end"], settling["kwh"] / gain * 100))
        del estimates[:-CAPACITY_HISTORY]
        self.convert_pending()

    def _add_soc(self, when: datetime, soc: float) -> None:
        previous, self._soc = self._soc, soc
        previous_time, self._soc_time = self._soc_time, when
        odometer_before, self._odometer_at_soc = self._odometer_at_soc, self._odometer
        if self._session is not None:
            return
        topped_up = False
        if self._settling is not None:
            topped_up = bool(self._settling.get("holes")) and self.capacity is not None
            self._finish_settling(soc)
        if previous is None or previous_time is None:
            return

        change = soc - previous
        if change > 0:
            recent_session = (
                self._last_session_end is not None
                and when - self._last_session_end <= SETTLE_TIME
            )
            if self._continues_unseen_charge(previous_time) or (
                change > UNSEEN_CHARGE and not recent_session
            ):
                # A charge between readings that never showed its power.
                self._add_unseen_charge(previous_time, previous, when, soc)
                return
            if recent_session:
                # Still charging, by the vehicle's word, with no power
                # readings: energy that went in. Otherwise it is the charge
                # settling, not energy coming back.
                # Settling a session with holes has already counted the rise.
                if (
                    self._car_charging
                    and not topped_up
                    and (capacity := self.capacity) is not None
                ):
                    self._add_charged(when, change / 100 * capacity, dc=False)
                return

        used = -change
        driving = (
            odometer_before is not None
            and self._odometer is not None
            and self._odometer > odometer_before
        )
        # While plugged in the vehicle draws on the grid. A drop then,
        # typically just before charging starts, is the vehicle correcting its
        # state of charge for energy used earlier: consumption, but not use
        # while parked.
        driving = driving or self._plugged_in is True
        if driving or used > 0:
            self._book_use(when, used, driving=driving)
            return
        # A rise while parked takes back what was used since it parked. Any
        # more is the battery recovering from the trip before: after driving in
        # the cold, the state of charge comes back up by a few percent within
        # hours. The trip used that much less.
        parked = max(used, -self._parked_since) if self._drove else used
        if parked:
            self._book_use(when, parked, driving=False)
        if used < parked:
            self._book_use(when, used - parked, driving=True, recovered=True)

    def _book_use(
        self, when: datetime, used: float, *, driving: bool, recovered: bool = False
    ) -> None:
        """Book charge used, or taken back when negative, in percentage points."""
        if driving:
            self._parked_since = 0.0
            if not recovered:
                self._drove = True
                self._drive_temperature = self._temperature
        else:
            self._parked_since += used
        for bucket in self._buckets(when):
            bucket["drive" if driving else "parked"] += used
        if driving and (band := _band(self._drive_temperature)) is not None:
            self.bands.setdefault(band, {"km": 0.0, "drive": 0.0})["drive"] += used

        capacity = self.capacity
        kwh = None if capacity is None else used / 100 * capacity
        if not driving:
            self._parked_drops.append(
                {
                    "time": when,
                    "used": used,
                    "temperature": self._temperature,
                    "kwh": kwh,
                }
            )
        if kwh is None:
            if driving:
                self._pending_drive += used
            else:
                self._pending_parked += used
            return
        self.used_kwh += kwh
        if not driving:
            self.parked_kwh += kwh

    def _rebook_as_driving(self) -> None:
        """Move recent drops booked as parked: the odometer says it drove."""
        drops, self._parked_drops = self._parked_drops, []
        self._parked_since = 0.0
        self._drove = True
        self._drive_temperature = self._temperature
        for drop in drops:
            used = drop["used"]
            for bucket in self._buckets(drop["time"]):
                bucket["parked"] -= used
                bucket["drive"] += used
            if (band := _band(drop["temperature"])) is not None:
                self.bands.setdefault(band, {"km": 0.0, "drive": 0.0})["drive"] += used
            if drop["kwh"] is not None:
                self.parked_kwh -= drop["kwh"]
            else:
                self._pending_parked -= used
                self._pending_drive += used

    def convert_pending(self) -> None:
        """Book the charge used before any capacity was known, once one is."""
        capacity = self.capacity
        if capacity is None:
            return
        pending = self._pending_drive + self._pending_parked
        self.used_kwh += pending / 100 * capacity
        self.parked_kwh += self._pending_parked / 100 * capacity
        self._pending_drive = self._pending_parked = 0.0
        for drop in self._parked_drops:
            if drop["kwh"] is None:
                drop["kwh"] = drop["used"] / 100 * capacity

    # -- figures -------------------------------------------------------------

    @property
    def own_capacity(self) -> float | None:
        """This tracker's capacity in kWh: estimated, or else as reported."""
        return _best_capacity(
            self.capacity_estimates, self.reported_capacity, self.rough_estimates
        )

    @property
    def capacity(self) -> float | None:
        """The capacity used for converting charge to kWh."""
        if self._capacity_source is not None:
            return self._capacity_source()
        return self.own_capacity

    def to_dict(self) -> dict[str, Any]:
        """Return the state, for storing between restarts."""
        return {
            "first_time": _iso(self.first_time),
            "last_time": _iso(self.last_time),
            "weeks": self.weeks,
            "months": self.months,
            "bands": self.bands,
            "capacity_estimates": [
                [when.isoformat(), kwh] for when, kwh in self.capacity_estimates
            ],
            "rough_estimates": [
                [when.isoformat(), kwh] for when, kwh in self.rough_estimates
            ],
            "reported_capacity": None
            if self.reported_capacity is None
            else [self.reported_capacity[0].isoformat(), self.reported_capacity[1]],
            "charged_kwh": self.charged_kwh,
            "used_kwh": self.used_kwh,
            "parked_kwh": self.parked_kwh,
            "sessions": self.sessions,
            "last_session": self.last_session,
            "pending": [self._pending_drive, self._pending_parked],
            "soc": [self._soc, _iso(self._soc_time)],
            "odometer": [self._odometer, self._odometer_at_soc],
            "temperature": self._temperature,
            "power": [self._power, _iso(self._power_time)],
            "charge_type": self._charge_type,
            "last_session_end": _iso(self._last_session_end),
            "car_charging": self._car_charging,
            "plugged_in": self._plugged_in,
            "parked_since": [self._parked_since, self._drove, self._drive_temperature],
            "parked_drops": [
                {**drop, "time": drop["time"].isoformat()}
                for drop in self._parked_drops
            ],
            "settling": None
            if self._settling is None
            else {**self._settling, "end": self._settling["end"].isoformat()},
            "session": None
            if self._session is None
            else {
                **self._session,
                "start": self._session["start"].isoformat(),
                "last": self._session["last"].isoformat(),
            },
        }

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        tz: tzinfo = UTC,
        *,
        capacity: Callable[[], float | None] | None = None,
    ) -> VehicleMetrics:
        """Restore a tracker stored with :meth:`to_dict`."""
        metrics = cls(tz, capacity=capacity)
        metrics.first_time = _from_iso(data.get("first_time"))
        metrics.last_time = _from_iso(data.get("last_time"))
        metrics.weeks = data.get("weeks") or {}
        metrics.months = data.get("months") or {}
        metrics.bands = data.get("bands") or {}
        metrics.capacity_estimates = _estimates(data.get("capacity_estimates"))
        metrics.rough_estimates = _estimates(data.get("rough_estimates"))
        # Absent in state stored by earlier versions.
        if reported := data.get("reported_capacity"):
            metrics.reported_capacity = next(iter(_estimates([reported])), None)
        metrics.charged_kwh = float(data.get("charged_kwh") or 0)
        metrics.used_kwh = float(data.get("used_kwh") or 0)
        metrics.parked_kwh = float(data.get("parked_kwh") or 0)
        metrics.sessions = int(data.get("sessions") or 0)
        metrics.last_session = data.get("last_session")
        metrics._pending_drive, metrics._pending_parked = data.get("pending") or [0, 0]
        soc, soc_time = data.get("soc") or [None, None]
        metrics._soc, metrics._soc_time = soc, _from_iso(soc_time)
        metrics._odometer, metrics._odometer_at_soc = data.get("odometer") or [
            None,
            None,
        ]
        metrics._temperature = data.get("temperature")
        power, power_time = data.get("power") or [None, None]
        metrics._power, metrics._power_time = power, _from_iso(power_time)
        metrics._charge_type = data.get("charge_type")
        metrics._last_session_end = _from_iso(data.get("last_session_end"))
        metrics._car_charging = data.get("car_charging")
        metrics._plugged_in = data.get("plugged_in")
        # Absent in state stored by earlier versions.
        (
            metrics._parked_since,
            metrics._drove,
            metrics._drive_temperature,
        ) = data.get("parked_since") or [0.0, False, None]
        metrics._parked_drops = [
            {**drop, "time": when}
            for drop in data.get("parked_drops") or []
            if (when := _from_iso(drop["time"])) is not None
        ]
        if (settling := data.get("settling")) and (
            end := _from_iso(settling.get("end"))
        ):
            metrics._settling = {**settling, "end": end}
        if session := data.get("session"):
            start, last = _from_iso(session["start"]), _from_iso(session["last"])
            if start is not None and last is not None:
                metrics._session = {**session, "start": start, "last": last}
        return metrics


def _estimates(stored: list[list[Any]] | None) -> list[tuple[datetime, float]]:
    return [
        (when, float(kwh))
        for raw, kwh in stored or []
        if (when := _from_iso(raw)) is not None
    ]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# -- combining a history import with the live feed ---------------------------


@dataclass
class Summary:
    """The figures of one or more trackers, combined for display."""

    capacity: float | None
    weeks: dict[str, dict[str, float]]
    months: dict[str, dict[str, float]]
    bands: dict[str, dict[str, float]]
    capacity_by_month: dict[str, float]
    sessions: int
    last_session: dict[str, Any] | None

    def consumption(self, bucket: dict[str, float] | None) -> float | None:
        """Return kWh/100 km for a week or month, or ``None``."""
        if bucket is None or self.capacity is None or bucket["km"] < MIN_DISTANCE_KM:
            return None
        used = (bucket["drive"] + bucket["parked"]) / 100 * self.capacity
        return round(used / bucket["km"] * 100, 1)

    def band_consumption(self, band: str) -> float | None:
        """Return kWh/100 km while driving in a temperature band."""
        data = self.bands.get(band)
        if data is None or self.capacity is None or data["km"] < MIN_DISTANCE_KM:
            return None
        return round(data["drive"] / 100 * self.capacity / data["km"] * 100, 1)

    def dc_share(self) -> float | None:
        """Return the share of energy charged by DC, in percent."""
        charged = sum(bucket["charged"] for bucket in self.months.values())
        if charged <= 0:
            return None
        dc = sum(bucket["dc"] for bucket in self.months.values())
        return round(dc / charged * 100, 1)

    def table(self, buckets: dict[str, dict[str, float]], last: int) -> dict[str, Any]:
        """Return the most recent periods' figures, for sensor attributes."""
        result: dict[str, Any] = {}
        for key in sorted(buckets)[-last:]:
            bucket = buckets[key]
            capacity = self.capacity
            result[key] = {
                "consumption": self.consumption(bucket),
                "distance": round(bucket["km"]),
                "charged": round(bucket["charged"], 1),
                "parked": round(bucket["parked"] / 100 * capacity, 1)
                if capacity is not None
                else None,
                "temperature": round(bucket["temp_sum"] / bucket["temp_n"], 1)
                if bucket["temp_n"]
                else None,
            }
        return result


def summarize(*trackers: VehicleMetrics) -> Summary:
    """Combine trackers covering different, non-overlapping periods."""
    weeks: dict[str, dict[str, float]] = {}
    months: dict[str, dict[str, float]] = {}
    bands: dict[str, dict[str, float]] = {}
    estimates: list[tuple[datetime, float]] = []
    sessions = 0
    last_session: dict[str, Any] | None = None
    by_month: dict[str, list[float]] = {}
    rough = not any(tracker.capacity_estimates for tracker in trackers)
    for tracker in trackers:
        for target, source in ((weeks, tracker.weeks), (months, tracker.months)):
            for key, bucket in source.items():
                merged = target.setdefault(key, _new_bucket())
                for field, value in bucket.items():
                    merged[field] = merged.get(field, 0.0) + value
        for key, band in tracker.bands.items():
            merged = bands.setdefault(key, {"km": 0.0, "drive": 0.0})
            merged["km"] += band["km"]
            merged["drive"] += band["drive"]
        own = tracker.rough_estimates if rough else tracker.capacity_estimates
        estimates.extend(own)
        for when, kwh in own:
            # Months as the tracker counts them, so the trend lines up with
            # the monthly figures.
            month = when.astimezone(tracker.tz).strftime("%Y-%m")
            by_month.setdefault(month, []).append(kwh)
        sessions += tracker.sessions
        if tracker.last_session is not None and (
            last_session is None or tracker.last_session["end"] > last_session["end"]
        ):
            last_session = tracker.last_session

    reported = max(
        (t.reported_capacity for t in trackers if t.reported_capacity is not None),
        default=None,
    )
    return Summary(
        capacity=_best_capacity(
            [] if rough else estimates, reported, estimates if rough else []
        ),
        weeks=weeks,
        months=months,
        bands=bands,
        capacity_by_month={
            month: round(statistics.median(values), 1)
            for month, values in sorted(by_month.items())
            if len(values) >= CAPACITY_MONTH_MIN
        },
        sessions=sessions,
        last_session=last_session,
    )
