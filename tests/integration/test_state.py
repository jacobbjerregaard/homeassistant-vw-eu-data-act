"""Tests for how the vehicle's state is built from datasets over time."""

from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util

from custom_components.vwg_eu_data_act.api.dataset import Dataset
from custom_components.vwg_eu_data_act.api.dictionary import load_data_dictionary
from custom_components.vwg_eu_data_act.api.exception import (
    EudaActionRequiredError,
    EudaError,
)
from custom_components.vwg_eu_data_act.const import MAX_FILE_ATTEMPTS, RATE_LIMIT_PAUSE
from custom_components.vwg_eu_data_act.descriptions import SENSORS, read_value
from custom_components.vwg_eu_data_act.vehicle_metrics import observation_from
from tests.conftest import load_fixture

from .conftest import delivery


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _state(hass, name):
    return hass.states.get(f"sensor.id_4_{name}").state


def _parked(client, name, minute):
    client.files.append(delivery(name, minute))
    client.datasets[name] = Dataset.from_json(load_fixture("meb_reduced_dataset.json"))


async def test_parked_vehicle_keeps_its_last_known_values(hass, client, config_entry):
    await _setup(hass, config_entry)
    _parked(client, "b.zip", 15)
    await _refresh(hass, config_entry)

    # Left out of the reduced dataset: still the last known values.
    assert _state(hass, "odometer") == "10256"
    assert _state(hass, "charging_power") == "9.899994"
    # Carried by the reduced dataset: updated.
    assert _state(hass, "charging_state") == "charge_state_not_ready_for_charging"
    # battery_level_HV is the only state of charge a parked vehicle sends.
    assert _state(hass, "battery_level") == "67.0"
    assert _state(hass, "last_reported") == "2026-09-20T11:30:00+00:00"


async def test_pinned_key_ignores_the_charge_start_duplicate(
    hass, client, config_entry
):
    await _setup(hass, config_entry)
    # The fixture also holds a "SoC when charging started" of 50 under a
    # lower key; the pinned key's 72 is the one shown.
    assert _state(hass, "battery_level") == "72"


async def test_startup_merges_recent_datasets_oldest_first(hass, client, config_entry):
    # A restart while parked: the newest dataset alone is the reduced one.
    _parked(client, "b.zip", 15)
    await _setup(hass, config_entry)

    assert client.downloads == ["a.zip", "b.zip"]
    assert _state(hass, "odometer") == "10256"
    assert _state(hass, "battery_level") == "67.0"


async def test_unreadable_newest_file_falls_back_and_is_eventually_skipped(
    hass, client, config_entry
):
    await _setup(hass, config_entry)
    _parked(client, "b.zip", 15)
    _parked(client, "c.zip", 30)
    client.download_errors["c.zip"] = EudaError("corrupt")

    await _refresh(hass, config_entry)
    # b.zip got through; the sensors stay available and current.
    assert _state(hass, "battery_level") == "67.0"
    assert config_entry.runtime_data.data.file.name == "b.zip"

    for _ in range(MAX_FILE_ATTEMPTS + 2):
        await _refresh(hass, config_entry)
    assert client.downloads.count("c.zip") == MAX_FILE_ATTEMPTS
    assert _state(hass, "battery_level") == "67.0"


async def test_first_load_fails_when_nothing_can_be_read(hass, client, config_entry):
    client.download_errors["a.zip"] = EudaError("down", status=503)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_failed_request_lookup_keeps_state(hass, client, config_entry):
    await _setup(hass, config_entry)
    client.files = []
    client.identifier_error = EudaError("down", status=503)
    await _refresh(hass, config_entry)
    assert _state(hass, "battery_level") == "72"


async def test_account_needing_attention(hass, client, config_entry):
    client.login_error = EudaActionRequiredError("terms")
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert "sign in once in a browser" in config_entry.reason
    # Not a password problem, so no reauthentication is started.
    assert not hass.config_entries.flow.async_progress()


def test_pinned_keys_match_the_dictionary():
    dictionary = load_data_dictionary()
    for description in SENSORS:
        for field in description.fields:
            assert field.key is not None, field.name
            assert dictionary[field.key].name == field.name


async def test_failed_file_is_retried_after_a_newer_one_was_merged(
    hass, client, config_entry
):
    await _setup(hass, config_entry)
    _parked(client, "b.zip", 15)
    _parked(client, "c.zip", 30)
    client.download_errors["b.zip"] = EudaError("down", status=503)
    await _refresh(hass, config_entry)
    assert config_entry.runtime_data.data.file.name == "c.zip"

    client.download_errors.clear()
    await _refresh(hass, config_entry)
    await _refresh(hass, config_entry)
    assert client.downloads == ["a.zip", "b.zip", "c.zip", "b.zip"]
    # The state does not move back to the older file.
    assert config_entry.runtime_data.data.file.name == "c.zip"


async def test_too_many_requests_pauses_without_giving_up_on_files(
    hass, client, config_entry, freezer
):
    freezer.move_to(dt_util.utcnow())
    await _setup(hass, config_entry)
    _parked(client, "b.zip", 15)
    _parked(client, "c.zip", 30)
    client.download_errors["b.zip"] = EudaError("slow down", status=429)

    for _ in range(MAX_FILE_ATTEMPTS + 1):
        # One attempt, then the portal is left alone, c.zip included.
        client.downloads.clear()
        await _refresh(hass, config_entry)
        await _refresh(hass, config_entry)
        assert client.downloads == ["b.zip"]
        assert _state(hass, "battery_level") == "72"
        freezer.tick(RATE_LIMIT_PAUSE)

    client.download_errors.clear()
    await _refresh(hass, config_entry)
    assert config_entry.runtime_data.data.file.name == "c.zip"
    assert _state(hass, "battery_level") == "67.0"


async def test_too_many_requests_for_the_listing(hass, client, config_entry, freezer):
    freezer.move_to(dt_util.utcnow())
    await _setup(hass, config_entry)
    client.list_error = EudaError("slow down", status=429)
    await _refresh(hass, config_entry)
    client.list_error = None
    _parked(client, "b.zip", 15)

    await _refresh(hass, config_entry)
    assert client.downloads == ["a.zip"]
    assert _state(hass, "battery_level") == "72"
    freezer.tick(RATE_LIMIT_PAUSE)
    await _refresh(hass, config_entry)
    assert client.downloads == ["a.zip", "b.zip"]


def test_charge_start_is_not_the_battery_level():
    # A charging vehicle sends the state of charge when charging started under
    # the same name, without the current one.
    point = {
        "key": "7bddd5e7-43a4-3878-bd63-9502782f77a5",
        "dataFieldName": "battery_state_report.soc",
        "value": "41",
    }
    description = next(d for d in SENSORS if d.key == "battery_level")
    dataset = Dataset.from_json({"Data": [point]})
    assert read_value(description, dataset)[0] is None

    current = {**point, "key": "506cb83e-f99f-3af3-bbeb-0429b69a78d9", "value": "80"}
    dataset = Dataset.from_json({"Data": [point, current]})
    assert read_value(description, dataset)[0] == 80


def test_observation_holds_the_charging_and_plug_state():
    file = delivery("a.zip", 0)
    dataset = Dataset.from_json(load_fixture("meb_dataset.json"))
    observation = observation_from(file, dataset)
    assert observation.charging is True
    assert observation.plugged_in is True
    parked = Dataset.from_json(load_fixture("meb_reduced_dataset.json"))
    assert observation_from(file, parked).charging is False
