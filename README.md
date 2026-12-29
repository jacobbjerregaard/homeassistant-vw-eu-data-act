[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)

[![CodeQL](https://github.com/jacobbjerregaard/homeassistant-vw-eu-data-act/actions/workflows/codeql.yml/badge.svg)](https://github.com/jacobbjerregaard/homeassistant-vw-eu-data-act/actions/workflows/codeql.yml)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

# VW Group EU Data Act for Home Assistant

A Home Assistant custom integration that reads your vehicle's data from the
Volkswagen Group [EU Data Act portal](https://eu-data-act.vwgroup-datahub.com/).

Under the EU Data Act, owners of connected vehicles are entitled to the data
their vehicle generates, free of charge. The portal serves it for Volkswagen,
Audi, Škoda, SEAT and CUPRA vehicles. This integration downloads the datasets
the portal produces and turns them into sensors. It does not need a paid
connected-services subscription.

> **Status: early development.** The portal has no public API. This
> integration replays what the portal's web front end does, so a change on
> VW Group's side can break it without notice.

## Before you start: set up a continuous data request

The integration only downloads data the portal has already produced. It
cannot create the data request for you.

1. Sign in at <https://eu-data-act.vwgroup-datahub.com/> with your brand
   account (Volkswagen ID, myAudi, myŠkoda, SEAT or CUPRA ID).
2. Under **Data clusters**, link your vehicle if it is not already listed.
3. Choose **Get customised data** and set up a **continuous** data request
   with a **15-minute** frequency.
4. Wait for the first dataset to appear. That can take a few hours.

## Installation

### HACS

The integration is in the HACS default store.

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jacobbjerregaard&repository=homeassistant-vw-eu-data-act&category=integration)

1. In HACS, search for **VW Group EU Data Act** (or use the button above).
2. Install it, then restart Home Assistant.
3. Go to **Settings -> Devices & services -> Add integration** and search for
   **VW Group EU Data Act**.

### Manual

Copy `custom_components/vwg_eu_data_act` into your Home Assistant
`config/custom_components` directory and restart.

## Configuration

Pick your brand and sign in with the same e-mail and password you use on the
portal. Then choose a vehicle. Each vehicle is a separate config entry; add the
integration again for a second vehicle.

### Nominal battery capacity

Under **Configure** on the integration's card, **Nominal battery capacity**
is where you enter the battery's nominal usable capacity from the vehicle's
specification: for example 77 kWh for an ID.7 Pro or 86 kWh for an ID.7 Pro S. The VIN does not say which
battery a vehicle has; in Denmark, Motorregistret shows the variant.

It is only used for the **Battery health** sensor. Consumption and the other
figures keep using the capacity estimated from charging, which is measured
on your vehicle, or the one your vehicle reports until there is an estimate. A large gap between the two can also mean the estimate
reads low, rather than a worn battery: the charging power the vehicle
reports can be somewhat below what actually goes into the battery.

## How it works

* The delivery listing is checked every 5 minutes. A new dataset is
  downloaded only when one has appeared, roughly every 15 minutes.
* A dataset is not a full snapshot: while the vehicle is parked and asleep the
  portal delivers reduced ones that leave most fields out. The vehicle's state
  is therefore every dataset so far, merged in order, so a sensor keeps its
  last known value until the vehicle reports a new one. At start-up the
  8 newest datasets (about two hours) are merged, so a restart while the
  vehicle is parked does not leave the sensors empty.
* The portal fails with a server error now and then. The last state is kept
  through up to three failures in a row before the sensors go unavailable. A
  dataset that cannot be downloaded is retried on the next polls, then
  skipped; the ones before and after it are still used.
* When the portal answers that it gets too many requests, it is left alone for
  15 minutes. The sensors keep their values, and nothing is skipped.
* If the data request is deleted and set up again on the portal, it gets a
  new identifier. The integration follows it automatically.
* When the password stops working, Home Assistant asks you to sign in again.
  When the account instead needs something confirmed, such as new terms of
  use, the integration says so: sign in once at the portal in a browser.
* Error messages and logs never contain the VIN or the data request
  identifier, so they are safe to paste into an issue.

## Sensors

A sensor is created once the vehicle reports a value for it, so an electric
car gets no fuel level sensor and a petrol car no battery sensor. Field names
differ between MEB/SSP vehicles (the ID. family, Enyaq, Born, Q4) and older
platforms; each sensor reads whichever one the vehicle sends.

| Sensor | MEB/SSP field | Older platforms |
| --- | --- | --- |
| Battery level | `battery_state_report.soc` | `state_of_charge`, `hv_soc` |
| Target battery level | `settings.target_soc`, `battery_care_mode.charge_bcam_threshold` | |
| Charging power | `battery_state_report.charge_power` | |
| Charging time remaining | `battery_state_report.remaining_charging_time_complete` | `remaining_charging_time` |
| Charging state | `charging_state_report.current_charge_state` | `charging_state` |
| Plug state | | `plug_state` |
| Odometer | `mileage.value` | `mileage` |
| Range | `estimatedcruisingrangeprimary.value` | `cruising_range_combined` |
| Fuel level | | `fuel_level_current_level` |
| Outside temperature | `outdoor_temperature` | `outside_temperature` |
| Last reported *(diagnostic)* | newest `car_captured_time` or `timestampUtc` | |
| Dataset delivered *(diagnostic)* | when the portal created the dataset | |

**Target battery level** follows the charging profile in use, if that has a
charge limit of its own. The portal delivers the profiles' limits but not which
profile is active, so the integration works it out from how the car charges.
Until a charge has shown which it is, the sensor has the car's own limit, unless
all profiles have the same one. The car's own limit is also in the
`settings.target_soc` sensor, one of those described below.

### Every other data point

Every data point in a dataset also gets a sensor of its own, **disabled by
default** and listed under the device's diagnostic entities. Enable the ones
you want. Each is named after the field the vehicle sends, and carries VW's
description of it, its data clusters and when the vehicle measured it as
attributes. Where VW's data dictionary states a unit that maps cleanly onto
Home Assistant (%, km, min, kW, kWh, °C, deci-Kelvin, bar, V, ...), the sensor
has that unit and records long-term statistics.

If your vehicle reports something that deserves a curated sensor, download
the diagnostics from the device page (the VIN, credentials and position are
redacted) and open an issue with it.

## Importing history

The continuous feed starts when you set it up, but the portal can also
produce a **one-off export** of everything VW Group's backend holds for your
vehicle: months of readings. **Import history** adds that history to
Home Assistant's long-term statistics, so statistics graphs and cards reach back to before the integration was installed.

1. On the portal, under **Data clusters → Get customised data**, request a
   **one-time** export of your vehicle's data, and download it when it is
   ready. It is a JSON file, or a ZIP holding one, and can be hundreds of
   megabytes.
2. Under **Settings → Devices & services → VW Group EU Data Act**, choose
   **Configure** for the vehicle, then **Import history**.
3. Pick the ZIP file as you downloaded it, and submit. Home Assistant deletes
   its copy after the import.

Home Assistant accepts uploads of up to 100 MB. The ZIP is usually well below
that, unlike the JSON file in it. If you reach Home Assistant through a reverse
proxy, the proxy may have a lower limit of its own.

For a larger file, or to import from an automation, there is also an action:

1. Put the file where Home Assistant may read it: the media folder (for
   example `/media/export.json`) or the `www` folder in your configuration
   folder (`www/export.json`). Anyone who knows the address of a file in `www`
   can download it without signing in, so delete it from there afterwards.
2. In **Developer tools → Actions**, run **VW Group EU Data Act: Import
   history**, pick the vehicle and enter the file's path.

What gets imported:

| Sensor | From the export's |
| --- | --- |
| Battery level | `currentSOCInPct` |
| Range | `cruisingRangeElectricInKm` |
| Charging power | `chargePowerInKW` |
| Outside temperature | `temperatureOutsideVehicle` (Kelvin) |
| Odometer | `mileage` |

* The history is stored as hourly statistics (average, minimum and maximum;
  for the odometer, its reading and running total), which is what Home
  Assistant keeps long term. It does not appear as individual state changes
  in the history panel.
* Only the time **before** a sensor's existing statistics is filled in, so
  nothing Home Assistant recorded itself is overwritten, and running the
  import again with the same export changes nothing.
* Running totals (the odometer, energy and charging sessions) are raised so
  that they start at zero. Versions up to 0.3.4 let them start below it, which
  showed as a large negative change in the first hour; importing the export
  again puts that right. The same goes for an import made before Home
  Assistant has any statistics for the sensor.
* When a sensor does not exist yet, because the continuous feed has not
  delivered anything, its history goes into a statistic of its own instead,
  `vwg_eu_data_act:<vin>_<sensor>`, which a statistics graph card can show.
* The file is read a piece at a time, so even a large export needs little
  memory. A 270 MB export takes a few seconds.
* The export's field names were taken from an ID.7 export. If yours uses
  others, the history of those sensors is not imported;
  please open an issue.

## Calculated figures

Besides what the vehicle reports, the integration works out figures from
how those readings change over time. They come from the continuous feed as it
arrives and, when you import a one-off export, from the vehicle's history.

| Sensor | What it shows |
| --- | --- |
| Energy charged | Energy put into the battery, as a running total you can add to the **Energy dashboard** |
| Energy used | Energy taken out of the battery (net of regeneration) |
| Energy used while parked | The part used while not driving: preconditioning, standby |
| Charging sessions | Number of charges; the `including_history` attribute counts imported ones too |
| Consumption this week / last week | kWh/100 km per calendar week; *last week* lists the past 26 weeks as an attribute |
| Consumption this month / last month | kWh/100 km per month; *last month* lists the past 24 months as an attribute |
| Consumption below 0 °C, 0–10 °C, 10–20 °C, above 20 °C | Consumption while driving, by outside temperature |
| Usable battery capacity | Estimated from charging sessions, or else as the vehicle reports it; the `months` attribute is its trend |
| Battery health | That capacity as a percentage of the nominal capacity, once you set it (see [Configuration](#configuration)); with a monthly trend |
| Last charge energy, average power, peak power, type | The latest charging session, AC or DC |
| DC charging share | How much of the energy charged came from DC fast charging |

How they are worked out, and what to keep in mind:

* **Capacity** is the energy a charging session put in (integrated from the
  charging power) divided by the percentage it added, taken as the median of
  the sessions in the last six months that added at least 20 %. AC sessions
  averaging 6 kW or more are used if there are any: the vehicle reports AC
  power in whole kW, which understates slow charging. Single sessions vary by several kWh, as
  the state of charge is only reported in whole percent; the median is steady.
* **Gaps in the charging power:** when the power readings of a charge are more
  than 20 minutes apart, or stop before it ends, its energy is topped up to
  what the battery level gained, using the capacity. Its average power is that
  of the part whose power was seen.
* **Vehicles that report the charging power too rarely** never give such an
  estimate: the readings may be at most 20 minutes apart, and some vehicles
  report more than an hour apart. Until there is one, the energy a full battery
  holds is taken from what the vehicle reports
  (`energy_contents.maximal_energy_content.physical_value`), if it does.
* **Charges without a reported charging power** are recognised by the battery
  level rising. Their energy comes from the estimated capacity, and their
  average and peak power are unknown.
* **Energy used while parked** leaves out drops while the cable is plugged in,
  and drops followed by the odometer moving within 15 minutes. After a drive,
  especially in the cold, the battery level often comes back up by a few
  percent within hours without charging. Such a rise first cancels what was
  used while parked since the drive; the rest counts as the drive using that
  much less, so parked use does not go negative.
* **Consumption** is the net change in state of charge, converted to kWh
  with that capacity, over the distance on the odometer. Weekly and monthly
  consumption includes energy used while parked; the temperature bands only
  count driving.
* All energy figures are **battery-side**. What your charger draws from the
  grid is higher by the charging losses, typically 10 to 15 % for AC, which
  the data does not show.
* The continuous feed only sends a snapshot every 15 minutes, so figures
  from it are rougher than from an export's history, and settle over weeks
  rather than days.
* Weeks and months with less than 20 km of driving show no consumption.
* **Energy totals and the Energy dashboard:** the running totals only count
  what arrived live. Imported history goes into their long-term statistics
  instead, so the Energy dashboard shows past months without the sensor
  jumping by months of energy at once.
* The figures are kept in Home Assistant's storage and survive restarts.
  Importing another export replaces the imported part; only the time before
  the live feed started is used, so nothing is counted twice.

## The data dictionary

VW documents the 1,141 data points a continuous data request can deliver in
a PDF data dictionary, *List of Continuous Data*, available from the portal.
`custom_components/vwg_eu_data_act/data_dictionary.json` is generated from
it; the PDF itself is not part of this repository. To regenerate the JSON
from a newer edition:

```bash
pip install pdfplumber
python tools/parse_data_dictionary.py path/to/DataDictionary.pdf
```

## Development

The portal client under `custom_components/vwg_eu_data_act/api` does not
import Home Assistant, so it can be tested on its own:

```bash
pip install -r requirements_test.txt
pytest
```

The Home Assistant tests under `tests/integration` need the larger test
dependencies:

```bash
pip install -r requirements_test_ha.txt
pytest
```

The test datasets under `tests/fixtures` are synthetic. Do not commit real
datasets: they contain your VIN and account id.

## Credits

The portal's sign-in flow, endpoints and brand clients were worked out by the
community, in particular by [evcc](https://github.com/evcc-io/evcc) and
[hass-vw-eu-data-act](https://github.com/mikrohard/hass-vw-eu-data-act).

## Disclaimer

This project is not affiliated with or endorsed by Volkswagen AG, the
Volkswagen Group or any of its brands. Use it at your own risk.
