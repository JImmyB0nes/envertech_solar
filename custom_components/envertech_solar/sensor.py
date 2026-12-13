import asyncio
import logging
import re
from datetime import datetime, timedelta

import aiohttp
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .const import DOMAIN, MANUFACTURER

_LOGGER = logging.getLogger(__name__)

API_URL = "https://www.envertecportal.com/ApiStations/getStationInfo"
PANEL_POWER_URL = "https://www.envertecportal.com/ApiStations/GetStationPanelsPower2022"
PANEL_ENERGY_URL = "https://www.envertecportal.com/ApiStations/GetStationPanelEToday2022"

# Order matters: longer units must be checked before their shorter variants.
UNITS = (
    ("MWh", 1000),
    ("kWh", 1),
    ("kKh", 1),  # Envertech API typo; treat as kWh
    ("kWp", 1000),  # kilowatt-peak, e.g. UnitCapacity "7.00 kWp"
    ("kW", 1000),
    ("W", 1),
    ("EUR", 1),
    ("PLN", 1),
    ("€", 1),
    ("zł", 1),
    ("ton", 1),
)


def parse_numeric_value(value) -> float:
    """Convert Envertech API values with units into numeric values."""
    cleaned = str(value).replace("\xa0", " ").strip()
    factor = 1

    for unit, unit_factor in UNITS:
        if unit.casefold() in cleaned.casefold():
            cleaned = re.sub(re.escape(unit), "", cleaned, flags=re.IGNORECASE).strip()
            factor = unit_factor
            break

    # Supports:
    # 2,223.20 -> 2223.20
    # 2.223,20 -> 2223.20
    # 17,46     -> 17.46
    # 17.46     -> 17.46
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")

    return float(cleaned) * factor


async def fetch_data(session: aiohttp.ClientSession, station_id: str):
    """Fetch current data from the Envertech API."""
    params = {"stationID": station_id}

    async with asyncio.timeout(10), session.post(API_URL, params=params) as response:
        response.raise_for_status()
        payload = await response.json()

    # The API returns HTTP 200 even on errors; an unknown station yields
    # {"Status": "1", "Result": "...", "Data": null}.
    if payload is None or payload.get("Data") is None:
        message = (payload or {}).get("Result") or "No data returned by the API"
        raise UpdateFailed(f"Envertech API returned no data: {message}")

    return payload


async def _post_panel_api(session: aiohttp.ClientSession, url: str, form: dict) -> dict:
    """POST to a per-panel portal endpoint and return its Data object."""
    async with asyncio.timeout(10), session.post(url, data=form) as response:
        response.raise_for_status()
        payload = await response.json()

    return (payload or {}).get("Data") or {}


def _latest_sample(series) -> dict | None:
    """Return the newest {"T": time, "D": value} sample of a panel series."""
    samples = (series or {}).get("InvData") or []
    return samples[-1] if samples else None


async def fetch_panel_data(session: aiohttp.ClientSession, station_id: str) -> dict:
    """Fetch per-panel power and energy, keyed by panel serial number."""
    form = {
        "stationId": station_id,
        "gatewaysn": "",
        "date": dt_util.now().strftime("%Y-%m-%d"),
    }
    power = (await _post_panel_api(session, PANEL_POWER_URL, form)).get("InvData") or {}
    energy = (await _post_panel_api(session, PANEL_ENERGY_URL, form)).get("InvData") or {}

    panels = {}
    for sn in {**power, **energy}:
        # The portal reports in 5-minute steps; no sample yet today means 0.
        power_sample = _latest_sample(power.get(sn))
        energy_sample = _latest_sample(energy.get(sn))
        panels[sn] = {
            "power": float(power_sample["D"]) if power_sample else 0.0,
            "power_time": power_sample["T"] if power_sample else None,
            "energy_today": float(energy_sample["D"]) if energy_sample else 0.0,
        }

    return panels


class EnvertechDataUpdateCoordinator(DataUpdateCoordinator):
    """Coordinate Envertech Solar data updates."""

    def __init__(self, hass: HomeAssistant, station_id: str, update_interval: int = 30):
        super().__init__(
            hass,
            _LOGGER,
            name="Envertech Solar Data Coordinator",
            update_interval=timedelta(seconds=update_interval),
        )
        self.station_id = station_id
        self._session = async_get_clientsession(hass)

    async def _async_update_data(self):
        try:
            data = await fetch_data(self._session, self.station_id)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise UpdateFailed(f"Error fetching Envertech data: {err}") from err

        # Panel data is optional: a failure here must not break station sensors.
        try:
            data["Panels"] = await fetch_panel_data(self._session, self.station_id)
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError) as err:
            _LOGGER.warning("Error fetching Envertech panel data: %s", err)
            data["Panels"] = None

        return data


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Set up Envertech Solar sensors from a config entry."""
    station_id = entry.data["station_id"]
    coordinator = hass.data[DOMAIN][entry.entry_id]

    sensors = [
        ("UnitCapacity", "Capacity", "W", "mdi:solar-power"),
        ("Power", "Current Power", "W", "mdi:solar-power"),
        ("UnitEToday", "Daily Energy", "kWh", "mdi:solar-power"),
        ("UnitEMonth", "Monthly Energy", "kWh", "mdi:solar-power"),
        ("UnitEYear", "Yearly Energy", "kWh", "mdi:solar-power"),
        ("UnitETotal", "Total Energy", "kWh", "mdi:solar-power"),
        ("InvModel1", "Inverter Model", None, "mdi:solar-power"),
        ("StrPeakPower", "All-Time Peak Power", "W", "mdi:flash"),
        ("StrIncome", "Income", "EUR", "mdi:cash"),
        ("StrCO2", "Carbon Offset", "ton", "mdi:molecule-co2"),
        ("CreateTime", "Start Date", None, "mdi:view-day"),
    ]

    entities = [
        EnvertechSensor(coordinator, station_id, key, name, unit, icon)
        for key, name, unit, icon in sensors
    ]
    entities.append(EnvertechPeakTodaySensor(coordinator, station_id))

    async_add_entities(entities)

    known_panels: set[str] = set()

    @callback
    def _add_new_panels():
        """Add sensors for panels not seen before."""
        panels = (coordinator.data or {}).get("Panels") or {}
        new_panels = [sn for sn in panels if sn not in known_panels]
        if not new_panels:
            return

        known_panels.update(new_panels)
        async_add_entities(
            sensor_cls(coordinator, station_id, sn)
            for sn in new_panels
            for sensor_cls in (EnvertechPanelPowerSensor, EnvertechPanelEnergySensor)
        )

    _add_new_panels()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_panels))


class EnvertechSensor(CoordinatorEntity, SensorEntity):
    """Representation of a single Envertech sensor."""

    def __init__(self, coordinator, station_id, sensor_key, name, unit, icon=None):
        super().__init__(coordinator)

        self.station_id = station_id
        self.sensor_key = sensor_key
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon

        if unit == "kWh":
            self._attr_device_class = SensorDeviceClass.ENERGY
            # Month/year reset periodically; ENERGY allows total or total_increasing.
            if sensor_key in ("UnitEMonth", "UnitEYear"):
                self._attr_state_class = SensorStateClass.TOTAL
            else:
                self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        elif unit == "W":
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif sensor_key == "StrIncome":
            self._attr_device_class = SensorDeviceClass.MONETARY

    @property
    def unique_id(self):
        return f"{DOMAIN}_{self.sensor_key.lower()}_{self.station_id}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.station_id)},
            name="Envertech Solar Station",
            manufacturer=MANUFACTURER,
            model="Envertech API",
            entry_type="service",
            configuration_url="https://github.com/JImmyB0nes/envertech_solar",
        )

    @property
    def native_unit_of_measurement(self):
        """Return the detected ISO 4217 currency for the income sensor."""
        if self.sensor_key != "StrIncome":
            return self._attr_native_unit_of_measurement

        data = self.coordinator.data or {}
        station_data = data.get("Data") or {}
        value = str(station_data.get("StrIncome", "")).casefold()

        if "zł" in value or "pln" in value:
            return "PLN"

        return "EUR"

    @property
    def native_value(self):
        """Return the current native sensor value."""
        data = self.coordinator.data
        if not data or not data.get("Data"):
            return None

        value = data["Data"].get(self.sensor_key)
        if value is None:
            return None

        if self.sensor_key == "CreateTime":
            try:
                return value.split("GMT")[0].strip()
            except (AttributeError, TypeError) as err:
                _LOGGER.warning("Could not parse CreateTime '%s': %s", value, err)
                return None

        if self.sensor_key == "InvModel1":
            return value

        try:
            return parse_numeric_value(value)
        except (TypeError, ValueError) as err:
            _LOGGER.warning(
                "Could not convert value '%s' for sensor '%s': %s",
                value,
                self.sensor_key,
                err,
            )
            return None


class EnvertechPeakTodaySensor(CoordinatorEntity, RestoreEntity, SensorEntity):
    """Calculate and persist the daily peak power."""

    def __init__(self, coordinator, station_id):
        super().__init__(coordinator)

        self.station_id = station_id
        self._attr_name = "Daily Peak Power"
        self._attr_native_unit_of_measurement = "W"
        self._attr_icon = "mdi:flash"
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_state_class = SensorStateClass.MEASUREMENT

        self._peak_today = 0.0
        self._peak_time = None
        self._last_reset_date = None

    @property
    def unique_id(self):
        return f"{DOMAIN}_peak_power_today_{self.station_id}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.station_id)},
            name="Envertech Solar Station",
            manufacturer=MANUFACTURER,
            model="Envertech API",
            entry_type="service",
            configuration_url="https://github.com/JImmyB0nes/envertech_solar",
        )

    @property
    def native_value(self):
        return self._peak_today

    @property
    def extra_state_attributes(self):
        return {
            "peak_time": self._peak_time.strftime("%H:%M:%S")
            if self._peak_time
            else None,
            "last_reset": self._last_reset_date.isoformat()
            if self._last_reset_date
            else None,
        }

    def _update_peak_from_coordinator(self):
        """Update the daily peak value from coordinator data."""
        data = self.coordinator.data
        if not data or not data.get("Data"):
            return

        power_value = data["Data"].get("Power")
        if power_value is None:
            return

        try:
            power = parse_numeric_value(power_value)
        except (TypeError, ValueError):
            return

        today = dt_util.now().date()

        if self._last_reset_date != today:
            self._peak_today = 0.0
            self._peak_time = None
            self._last_reset_date = today

        if power > self._peak_today:
            self._peak_today = power
            self._peak_time = dt_util.now()

    def _handle_coordinator_update(self):
        """Handle coordinator updates before writing the new state."""
        self._update_peak_from_coordinator()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self):
        """Restore peak data after Home Assistant restarts."""
        last_state = await self.async_get_last_state()

        if last_state and last_state.state not in ("unknown", "unavailable"):
            try:
                self._peak_today = float(last_state.state)
            except (TypeError, ValueError):
                self._peak_today = 0.0

            peak_time = last_state.attributes.get("peak_time")
            if peak_time:
                try:
                    self._peak_time = datetime.strptime(peak_time, "%H:%M:%S")
                except ValueError:
                    self._peak_time = None

            last_reset = last_state.attributes.get("last_reset")
            if last_reset:
                try:
                    self._last_reset_date = datetime.fromisoformat(last_reset).date()
                except ValueError:
                    self._last_reset_date = None

        await super().async_added_to_hass()
        self._update_peak_from_coordinator()


class EnvertechPanelSensor(CoordinatorEntity, SensorEntity):
    """Base class for a per-panel (microinverter) sensor."""

    panel_key: str

    def __init__(self, coordinator, station_id, sn):
        super().__init__(coordinator)

        self.station_id = station_id
        self.sn = sn

    @property
    def unique_id(self):
        return f"{DOMAIN}_panel_{self.sn}_{self.panel_key}_{self.station_id}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.station_id}_{self.sn}")},
            name=f"Envertech Panel {self.sn}",
            manufacturer=MANUFACTURER,
            model="Microinverter",
            serial_number=self.sn,
            via_device=(DOMAIN, self.station_id),
        )

    @property
    def _panel(self) -> dict | None:
        panels = (self.coordinator.data or {}).get("Panels") or {}
        return panels.get(self.sn)

    @property
    def available(self) -> bool:
        return super().available and self._panel is not None

    @property
    def native_value(self):
        panel = self._panel
        return panel.get(self.panel_key) if panel else None


class EnvertechPanelPowerSensor(EnvertechPanelSensor):
    """Latest power reported for a single panel."""

    panel_key = "power"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:solar-panel"

    def __init__(self, coordinator, station_id, sn):
        super().__init__(coordinator, station_id, sn)
        self._attr_name = f"Panel {self.sn} Power"

    @property
    def extra_state_attributes(self):
        panel = self._panel or {}
        return {
            "serial_number": self.sn,
            "sample_time": panel.get("power_time"),
        }


class EnvertechPanelEnergySensor(EnvertechPanelSensor):
    """Energy generated today by a single panel."""

    panel_key = "energy_today"
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_icon = "mdi:solar-panel"

    def __init__(self, coordinator, station_id, sn):
        super().__init__(coordinator, station_id, sn)
        self._attr_name = f"Panel {self.sn} Daily Energy"
