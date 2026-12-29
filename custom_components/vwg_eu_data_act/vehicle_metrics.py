"""The calculated figures of one vehicle, kept up to date and stored.

Two trackers are kept apart:

* ``history``, built from the latest one-off export imported with the
  ``import_history`` action, and replaced by the next import;
* ``live``, fed from the continuous feed as its datasets arrive.

They cover separate periods (an import only uses what came before the live
tracker's first reading), so their weeks, months and capacity estimates are
simply added up for display. Running totals for the Energy dashboard come
from the live tracker alone; the history of those totals goes into long-term
statistics instead, where a sudden jump would not count as a real charge.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api.charging_profile import charge_type, find_active_profile
from .api.dataset import Dataset, DatasetFile
from .api.metrics import (
    Observation,
    Summary,
    VehicleMetrics,
    is_charging,
    is_plugged_in,
    summarize,
)
from .const import DOMAIN
from .descriptions import SENSORS, as_number, read_value

STORAGE_VERSION = 1
#: How long after a change the figures are written to disk.
SAVE_DELAY = 60

_KM_PER_MILE = 1.609344

#: The energy a full battery holds. The data dictionary states no unit. An
#: ID.7 reports 758.0, and an ID.7's charging history gave about 75 kWh, so it
#: is taken to be tenths of a kWh. Values outside the range are in some other
#: unit, or not valid.
_FULL_ENERGY = (
    "energy_contents.maximal_energy_content.physical_value",
    "09ed1319-7b17-31c6-ba74-817ce91a4c1d",
)
_FULL_ENERGY_RANGE = (100, 2000)
_DESCRIPTIONS = {description.key: description for description in SENSORS}


def full_energy(dataset: Dataset) -> float | None:
    """Return what the vehicle says a full battery holds, in kWh."""
    value = as_number(dataset.value(*_FULL_ENERGY))
    low, high = _FULL_ENERGY_RANGE
    return value / 10 if value is not None and low <= value <= high else None


def observation_from(file: DatasetFile, dataset: Dataset) -> Observation | None:
    """Return the readings a freshly delivered dataset holds for the metrics.

    Only the points in this dataset are used, never the merged state: a
    reduced dataset leaves the charging power out, and the last one seen
    would otherwise look like a charge that never ends.
    """
    when = dataset.captured_at or file.created
    if when is None:
        return None

    def read(key: str) -> float | None:
        value, unit = read_value(_DESCRIPTIONS[key], dataset)
        if not isinstance(value, int | float) or isinstance(value, bool):
            return None
        return value * _KM_PER_MILE if unit == "mi" else float(value)

    def read_text(key: str) -> str | None:
        value, _unit = read_value(_DESCRIPTIONS[key], dataset)
        return value if isinstance(value, str) else None

    charging_state = read_text("charging_state")
    observation = Observation(
        time=when,
        soc=read("battery_level"),
        odometer=read("odometer"),
        charge_power=read("charging_power"),
        charge_type=charge_type(dataset),
        temperature=read("outside_temperature"),
        charging=is_charging(charging_state),
        plugged_in=is_plugged_in(read_text("plug_state"), charging_state),
        full_energy=full_energy(dataset),
    )
    if (
        observation.soc is None
        and observation.odometer is None
        and observation.charge_power is None
        and observation.temperature is None
        and observation.full_energy is None
    ):
        return None
    return observation


class MetricsRuntime:
    """Holds a vehicle's trackers, feeds them and stores them."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Create empty trackers; call :meth:`async_load` to restore them."""
        self.hass = hass
        self._store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.metrics"
        )
        self.history: VehicleMetrics | None = None
        self.live = VehicleMetrics(self._tz, capacity=self._capacity)
        self.summary: Summary = summarize(self.live)
        #: The battery's nominal usable capacity, from the entry's options.
        self.nominal_capacity: float | None = None
        #: The charging profile in use, as the key of its charge limit, once a
        #: charge has shown which it is.
        self.active_profile: str | None = None

    @property
    def _tz(self):  # noqa: ANN202 - a tzinfo
        return dt_util.get_default_time_zone()

    def _capacity(self) -> float | None:
        return self.summary.capacity

    async def async_load(self) -> None:
        """Restore the trackers stored by an earlier run."""
        data = await self._store.async_load() or {}
        self.active_profile = data.get("active_profile")
        if history := data.get("history"):
            self.history = VehicleMetrics.from_dict(history, self._tz)
        if live := data.get("live"):
            self.live = VehicleMetrics.from_dict(
                live, self._tz, capacity=self._capacity
            )
        self._refresh()

    @callback
    def _refresh(self) -> None:
        trackers = [t for t in (self.history, self.live) if t is not None]
        self.summary = summarize(*trackers)
        # The live tracker converts with the summary's capacity, which it only
        # sees now.
        self.live.convert_pending()

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(self._data, SAVE_DELAY)

    def _data(self) -> dict:
        return {
            "history": self.history.to_dict() if self.history is not None else None,
            "live": self.live.to_dict(),
            "active_profile": self.active_profile,
        }

    @callback
    def add_datasets(self, received: list[tuple[DatasetFile, Dataset]]) -> None:
        """Feed the datasets the continuous feed just delivered."""
        added = False
        for file, dataset in received:
            if (observation := observation_from(file, dataset)) is not None:
                self.live.add(observation)
                added = True
        if added:
            self._refresh()
            self._save()

    @callback
    def update_active_profile(self, state: Dataset, latest: Dataset) -> None:
        """Look for the charging profile in use in a newly delivered dataset.

        ``state`` is every dataset so far merged, ``latest`` included.
        """
        found = find_active_profile(
            state,
            latest,
            self.active_profile,
            full_energy(state) or self.summary.capacity or self.nominal_capacity,
        )
        if found != self.active_profile:
            self.active_profile = found
            self._save()

    def health(self, capacity: float | None) -> float | None:
        """Return a capacity as a percentage of the nominal one."""
        if capacity is None or not self.nominal_capacity:
            return None
        return round(capacity / self.nominal_capacity * 100, 1)

    @property
    def live_since(self) -> datetime | None:
        """When the live tracker got its first reading, if it has."""
        return self.live.first_time

    async def async_set_history(self, history: VehicleMetrics) -> None:
        """Replace the imported history, and store it straight away."""
        self.history = history
        self._refresh()
        await self._store.async_save(self._data())

    async def async_flush(self) -> None:
        """Write pending changes now, such as when the entry unloads."""
        await self._store.async_save(self._data())


def this_and_last_week(now: datetime) -> tuple[str, str]:
    """Return the keys of the current and the previous ISO week."""
    return now.strftime("%G-W%V"), (now - timedelta(days=7)).strftime("%G-W%V")


def this_and_last_month(now: datetime) -> tuple[str, str]:
    """Return the keys of the current and the previous month."""
    first = now.replace(day=1)
    return now.strftime("%Y-%m"), (first - timedelta(days=1)).strftime("%Y-%m")
