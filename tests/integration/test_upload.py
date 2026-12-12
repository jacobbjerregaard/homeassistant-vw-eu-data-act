"""Tests for importing an export uploaded in the options flow."""

import io
import json
import zipfile
from unittest.mock import patch

import pytest
from aiohttp import FormData
from homeassistant.components.recorder import Recorder
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from tests.conftest import FIXTURES

EXPORT = (FIXTURES / "one_off_export.json").read_bytes()


@pytest.fixture
def mock_recorder_before_hass(recorder_db_url):
    """Prepare the recorder's database before hass is created."""


@pytest.fixture
async def upload(recorder_mock: Recorder, hass, hass_client, client, config_entry):
    """Upload a file the way the browser does, and submit it in the flow."""
    hass.config_entries.async_update_entry(
        config_entry, options={"nominal_capacity": 77.0}
    )
    assert await async_setup_component(hass, "file_upload", {})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    http = await hass_client()
    options = hass.config_entries.options

    async def _upload(content, name="export.zip", flow_id=None):
        if flow_id is None:
            result = await options.async_init(config_entry.entry_id)
            flow_id = result["flow_id"]
            result = await options.async_configure(flow_id, {"next_step_id": "upload"})
            assert result["step_id"] == "upload"
            assert not result["errors"]
        form = FormData()
        form.add_field("file", content, filename=name)
        response = await http.post("/api/file_upload", data=form)
        assert response.status == 200
        file_id = (await response.json())["file_id"]
        result = await options.async_configure(flow_id, {"export": file_id})
        if result["type"] is FlowResultType.SHOW_PROGRESS:
            assert result["progress_action"] == "importing"
            await hass.async_block_till_done()
            result = await options.async_configure(flow_id)
        await async_wait_recording_done(hass)
        # The upload is deleted, whether or not it could be imported.
        assert not hass.data["file_upload"].files
        return result

    return _upload


def _zip(content: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("export.json", content)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("content", "name"),
    [(_zip(EXPORT), "export.zip"), (EXPORT, "export.json")],
    ids=["zip", "json"],
)
async def test_upload_is_imported(hass, upload, config_entry, content, name):
    result = await upload(content, name)

    assert result["step_id"] == "finished"
    assert result["description_placeholders"] == {
        "start": "2026-09-01",
        "end": "2026-09-01",
        "sessions": "0",
        "hours": "3",
    }
    # Closing the summary keeps the options.
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {"nominal_capacity": 77.0}


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (b"not an export", "unreadable_export"),
        (EXPORT.replace(b"WVWZZZE1ZTEST0001", b"WVWZZZE1ZTEST0002"), "wrong_vehicle"),
        (json.dumps({"Data": [{"dataFieldName": "x"}]}).encode(), "nothing_to_import"),
    ],
    ids=["unreadable", "wrong vehicle", "no known readings"],
)
async def test_bad_upload_can_be_replaced(upload, content, error):
    result = await upload(content, "export.json")
    assert result["step_id"] == "upload"
    assert result["errors"] == {"base": error}

    result = await upload(_zip(EXPORT), flow_id=result["flow_id"])
    assert result["step_id"] == "finished"


async def test_unexpected_error_is_reported(upload, caplog):
    with patch(
        "custom_components.vwg_eu_data_act.options_flow.read_export_file",
        side_effect=RuntimeError("boom"),
    ):
        result = await upload(_zip(EXPORT))
    assert result["errors"] == {"base": "unknown"}
    assert "Could not import the uploaded export" in caplog.text
