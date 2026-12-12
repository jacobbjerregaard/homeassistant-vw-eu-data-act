"""Options flow for the VW Group EU Data Act integration.

It edits the one option, and imports a one-off export uploaded in the browser,
which spares the user from placing the file where Home Assistant may read it.

The option is the battery's nominal usable capacity, from the vehicle's
specification. The integration cannot know it (the VIN does not say which
battery a vehicle has), and it is only used to show the capacity estimated
from charging sessions as a percentage: battery health. Consumption and the
other figures keep using the estimate, which is measured on the vehicle.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import voluptuous as vol
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .api.export import ExportHistory, read_export_file
from .const import CONF_NOMINAL_CAPACITY
from .services import async_import_export

_LOGGER = logging.getLogger(__name__)

CONF_EXPORT = "export"

MIN_CAPACITY = 10.0
MAX_CAPACITY = 200.0


class EudaOptionsFlow(OptionsFlow):
    """Edit the nominal battery capacity, or import a one-off export."""

    def __init__(self) -> None:
        """Start without an import."""
        self._file_id = ""
        self._import: asyncio.Task[dict[str, Any]] | None = None
        self._error: str | None = None
        self._result: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose what to do."""
        return self.async_show_menu(step_id="init", menu_options=["battery", "upload"])

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and save the nominal capacity; leaving it empty clears it."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        current = self.config_entry.options.get(CONF_NOMINAL_CAPACITY)
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_NOMINAL_CAPACITY,
                    description={"suggested_value": current},
                ): vol.All(
                    selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=MIN_CAPACITY,
                            max=MAX_CAPACITY,
                            step=0.1,
                            unit_of_measurement="kWh",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Coerce(float),
                )
            }
        )
        return self.async_show_form(step_id="battery", data_schema=schema)

    async def async_step_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the export, also again after one that was no good."""
        if user_input is not None:
            self._file_id = user_input[CONF_EXPORT]
            return await self.async_step_importing()

        errors = {"base": self._error} if self._error else {}
        self._error = None
        schema = vol.Schema(
            {
                vol.Required(CONF_EXPORT): selector.FileSelector(
                    selector.FileSelectorConfig(accept=".zip,.json")
                )
            }
        )
        return self.async_show_form(
            step_id="upload", data_schema=schema, errors=errors, last_step=False
        )

    async def async_step_importing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Import in the background: a large export can outlast a request."""
        if self._import is None:
            self._import = self.hass.async_create_task(
                async_import_export(self.hass, self.config_entry, self._read_upload)
            )
        if not self._import.done():
            return self.async_show_progress(
                step_id="importing",
                progress_action="importing",
                progress_task=self._import,
            )

        task, self._import = self._import, None
        try:
            self._result = task.result()
        except ServiceValidationError as err:
            self._error = err.translation_key
        except Exception:
            _LOGGER.exception("Could not import the uploaded export")
            self._error = "unknown"
        return self.async_show_progress_done(
            next_step_id="upload" if self._error else "finished"
        )

    def _read_upload(self) -> ExportHistory:
        """Read the uploaded file, which is deleted afterwards. Blocking."""
        with process_uploaded_file(self.hass, self._file_id) as path:
            return read_export_file(path)

    async def async_step_finished(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show what was imported; the options stay as they are."""
        if user_input is not None:
            return self.async_create_entry(data=dict(self.config_entry.options))

        figures = self._result["figures"]
        hours = max((s["hours"] for s in self._result["series"].values()), default=0)
        return self.async_show_form(
            step_id="finished",
            data_schema=vol.Schema({}),
            description_placeholders={
                "start": _local_date(figures["from"]),
                "end": _local_date(figures["to"]),
                "sessions": str(figures["charging_sessions"]),
                "hours": str(hours),
            },
            last_step=True,
        )


def _local_date(time: str | None) -> str:
    """Return the local date of an ISO timestamp."""
    if time is None:
        return "–"
    return dt_util.as_local(datetime.fromisoformat(time)).date().isoformat()
