"""Coordinator that keeps one vehicle's state up to date."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api.client import EudaClient
from .api.dataset import Dataset, DatasetFile
from .api.dictionary import DataDictionary
from .api.exception import (
    EudaActionRequiredError,
    EudaAuthError,
    EudaError,
    EudaNoDataError,
)
from .const import (
    CONF_IDENTIFIER,
    CONF_VIN,
    DOMAIN,
    INITIAL_DATASETS,
    MAX_FILE_ATTEMPTS,
    MAX_TRANSIENT_FAILURES,
    RATE_LIMIT_PAUSE,
    UPDATE_INTERVAL,
)

if TYPE_CHECKING:
    from .vehicle_metrics import MetricsRuntime

_LOGGER = logging.getLogger(__name__)

_EPOCH = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class VehicleData:
    """The vehicle's state: every dataset so far, merged in order."""

    #: The newest delivery file merged into ``dataset``; ``None`` while the
    #: portal has not delivered anything yet.
    file: DatasetFile | None
    dataset: Dataset


#: Config entry whose ``runtime_data`` is the vehicle's coordinator.
type EudaConfigEntry = ConfigEntry[EudaCoordinator]


def _created(file: DatasetFile) -> datetime:
    return file.created or _EPOCH


class EudaCoordinator(DataUpdateCoordinator[VehicleData]):
    """Poll the delivery listing and merge each new dataset once."""

    config_entry: EudaConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: EudaConfigEntry,
        client: EudaClient,
        dictionary: DataDictionary,
    ) -> None:
        """Initialise the coordinator for the entry's vehicle."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} {config_entry.title}",
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.dictionary = dictionary
        self.vin: str = config_entry.data[CONF_VIN]
        self._transient_failures = 0
        #: The portal asked for fewer requests: it is not asked before this.
        self._paused_until: datetime | None = None
        #: Failed download attempts per delivery file name.
        self._file_failures: dict[str, int] = {}
        #: The datasets downloaded by the latest update, oldest first, each
        #: on its own rather than merged: the metrics must only see readings
        #: the vehicle actually sent at that time.
        self.received: list[tuple[DatasetFile, Dataset]] = []
        #: The vehicle's calculated figures; set up by the integration.
        self.metrics: MetricsRuntime | None = None

    @property
    def identifier(self) -> str:
        """The identifier of the vehicle's continuous data request."""
        return self.config_entry.data[CONF_IDENTIFIER]

    async def _async_update_data(self) -> VehicleData:
        if self._paused_until is not None:
            if dt_util.utcnow() < self._paused_until:
                self.received = []
                if self.data is not None and self.last_update_success:
                    return self.data
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={
                        "error": "The portal asked for fewer requests"
                    },
                )
            self._paused_until = None
        try:
            data = await self._async_fetch()
        except EudaAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except EudaActionRequiredError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="action_required"
            ) from err
        except EudaNoDataError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="no_data"
            ) from err
        except EudaError as err:
            if err.status == HTTPStatus.TOO_MANY_REQUESTS:
                self._pause()
            self._transient_failures += 1
            if (
                err.is_transient
                and self.data is not None
                and self._transient_failures < MAX_TRANSIENT_FAILURES
            ):
                _LOGGER.debug("Keeping the previous state after: %s", err)
                return self.data
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        self._transient_failures = 0
        return data

    def _pause(self) -> None:
        """Leave the portal alone for a while after it answered 429."""
        self._paused_until = dt_util.utcnow() + RATE_LIMIT_PAUSE
        _LOGGER.debug("Too many requests; next check after %s", self._paused_until)

    def _nothing_yet(self) -> VehicleData:
        """Return the previous state, or an empty one before any delivery.

        The entry sets up without data, so its sensors exist (as unknown)
        while a new data request has not produced anything yet. The history
        import needs them to put the past into.
        """
        if self.data is not None:
            return self.data
        return VehicleData(file=None, dataset=Dataset(vin=self.vin))

    async def _async_fetch(self) -> VehicleData:
        self.received = []
        files = await self._async_list_content()
        # A data request that was deleted and set up again on the portal gets
        # a new identifier, and the old one stops listing anything.
        if not files and await self._async_refresh_identifier():
            files = await self._async_list_content()

        if not files:
            return self._nothing_yet()

        # Forget failures of files that have rotated out of the listing.
        listed = {file.name for file in files}
        self._file_failures = {
            name: count for name, count in self._file_failures.items() if name in listed
        }

        pending = self._pending(files)
        if not pending:
            return self._nothing_yet()

        newest = self.data.file if self.data is not None else None
        dataset = (
            self.data.dataset
            if self.data is not None and self.data.file is not None
            else None
        )
        error: EudaError | None = None
        for file in pending:
            try:
                received = await self.client.download_dataset(
                    self.vin, self.identifier, file
                )
            except (EudaAuthError, EudaActionRequiredError):
                raise
            except EudaError as err:
                error = err
                if err.status == HTTPStatus.TOO_MANY_REQUESTS:
                    # The rest waits too. It is not the file's fault, so this
                    # does not count towards skipping it.
                    self._pause()
                    break
                self._record_failure(file, err)
                continue
            dataset = received if dataset is None else dataset.merged_with(received)
            self._file_failures.pop(file.name, None)
            # A retried file can be older than one merged before it.
            if newest is None or _created(file) > _created(newest):
                newest = file
                if self.metrics is not None:
                    self.metrics.update_active_profile(dataset, received)
            self.received.append((file, received))

        if dataset is None or newest is None:
            # Nothing could be read and there is no earlier state to show.
            assert error is not None
            raise error
        # Files that failed are retried on the next poll, up to a limit; the
        # state merged so far stays current meanwhile.
        return VehicleData(file=newest, dataset=dataset)

    async def _async_list_content(self) -> list[DatasetFile]:
        """Return the delivery files that hold data, oldest first."""
        files = await self.client.list_datasets(self.vin, self.identifier)
        return sorted((file for file in files if file.has_content), key=_created)

    def _pending(self, files: list[DatasetFile]) -> list[DatasetFile]:
        """Return the files to download and merge, oldest first.

        These are the new ones, and earlier ones that failed and have attempts
        left, even when a newer one has been merged since.
        """
        if self.data is None or self.data.file is None:
            candidates = files[-INITIAL_DATASETS:]
        else:
            merged = _created(self.data.file)
            candidates = [
                file
                for file in files
                if _created(file) > merged or file.name in self._file_failures
            ]
        return [
            file
            for file in candidates
            if self._file_failures.get(file.name, 0) < MAX_FILE_ATTEMPTS
        ]

    def _record_failure(self, file: DatasetFile, err: EudaError) -> None:
        attempts = self._file_failures.get(file.name, 0) + 1
        self._file_failures[file.name] = attempts
        if attempts >= MAX_FILE_ATTEMPTS:
            _LOGGER.warning(
                "Skipping the dataset delivered at %s after %d failed attempts: %s",
                file.created,
                attempts,
                err,
            )
        else:
            _LOGGER.debug(
                "Could not read the dataset delivered at %s: %s", file.created, err
            )

    async def _async_refresh_identifier(self) -> bool:
        """Look the data request up again; return whether it changed."""
        identifier = await self.client.get_request_identifier(self.vin)
        if identifier == self.identifier:
            return False
        _LOGGER.info("The data request was replaced on the portal; following it")
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_IDENTIFIER: identifier},
        )
        return True
