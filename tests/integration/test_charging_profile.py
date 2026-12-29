"""Tests for the target battery level while a charging profile is active."""

from custom_components.vwg_eu_data_act.api.dataset import Dataset
from tests.test_charging_profile import CHARGING, IMMEDIATE, PROFILE

from .conftest import VIN, delivery

TARGET = "sensor.id_4_target_battery_level"


def _points(*points):
    return Dataset.from_json(
        {
            "vin": VIN,
            "Data": [
                {"key": key, "dataFieldName": name, "value": str(value)}
                for key, name, value in points
            ],
        }
    )


def _settings(mode=IMMEDIATE):
    """The vehicle's own limit is 80, its profiles' are 70 and 90."""
    return _points(
        ("b3b04f31-b10e-38aa-b8ad-c0da7c06caea", "settings.target_soc", 80),
        (
            "45410f9e-b068-3dc7-9afb-238a2ef7454e",
            "charging_state_report.charge_mode",
            mode,
        ),
        (f"{PROFILE}_0", "profile_state_report.profiles.[0].target_soc", 70),
        (f"{PROFILE}_1", "profile_state_report.profiles.[1].target_soc", 90),
        (
            "09ed1319-7b17-31c6-ba74-817ce91a4c1d",
            "energy_contents.maximal_energy_content.physical_value",
            750,
        ),
    )


def _charge_to_90():
    """38 % and 40 kWh to go, in a 75 kWh battery."""
    return _points(
        ("506cb83e-f99f-3af3-bbeb-0429b69a78d9", "battery_state_report.soc", 38),
        (
            "c8cb205f-01c6-3c81-bda1-059b99ae6515",
            "battery_state_report.charge_power",
            10,
        ),
        (
            "7405c11f-4d20-36d2-8381-18364aa1f444",
            "battery_state_report.remaining_charging_time_complete",
            "14400s",
        ),
        (
            "a08cca2b-ed42-37bc-b160-d015ce205d3d",
            "charging_state_report.current_charge_state",
            CHARGING,
        ),
    )


def _parked():
    return _points(
        ("ac1108b1-b8cc-3db9-a663-03d387e42223", "battery_level_HV.value", 60)
    )


def _deliver(client, name, minute, dataset):
    client.files.append(delivery(name, minute))
    client.datasets[name] = dataset


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_target_follows_the_profile_in_use(hass, client, config_entry):
    client.datasets["a.zip"] = _settings()
    await _setup(hass, config_entry)
    # Nothing has shown which profile it is: the vehicle's own limit.
    assert hass.states.get(TARGET).state == "80"

    _deliver(client, "b.zip", 15, _charge_to_90())
    await _refresh(hass, config_entry)
    assert hass.states.get(TARGET).state == "90"

    _deliver(client, "c.zip", 30, _parked())
    await _refresh(hass, config_entry)
    assert hass.states.get(TARGET).state == "90"

    _deliver(client, "d.zip", 45, _settings("CHARGE_MODE_IMMEDIATELY_DEFAULT"))
    await _refresh(hass, config_entry)
    assert hass.states.get(TARGET).state == "80"


async def test_profile_is_remembered_across_a_restart(hass, client, config_entry):
    client.datasets["a.zip"] = _settings()
    _deliver(client, "b.zip", 15, _charge_to_90())
    await _setup(hass, config_entry)
    assert hass.states.get(TARGET).state == "90"
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    # The charge has rotated out of the listing since. The oldest dataset
    # left is a parked vehicle's, without the charge mode.
    client.files = []
    _deliver(client, "c.zip", 30, _parked())
    _deliver(client, "d.zip", 45, _settings())
    await _setup(hass, config_entry)
    assert hass.states.get(TARGET).state == "90"
