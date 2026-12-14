"""Climate platform for SmartTherm integration (Hybrid Local TCP + Cloud)."""
from __future__ import annotations

import asyncio
import logging

import async_timeout

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN, OCSTAT_API_BASE, SmartThermCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the SmartTherm climate platform from a config entry."""
    coordinator: SmartThermCoordinator = hass.data[DOMAIN][entry.entry_id]
    added_ids: set[str] = set()

    @callback
    def _async_add_new_entities() -> None:
        if not coordinator.data:
            return
        new_entities: list[SmartThermClimate] = []
        for device in coordinator.data:
            dev_id = device.get("device_id")
            if dev_id and dev_id not in added_ids:
                added_ids.add(dev_id)
                new_entities.append(SmartThermClimate(coordinator, dev_id))
        if new_entities:
            async_add_entities(new_entities)

    _async_add_new_entities()
    entry.async_on_unload(coordinator.async_add_listener(_async_add_new_entities))


class SmartThermClimate(CoordinatorEntity[SmartThermCoordinator], ClimateEntity):
    """Representation of a SmartTherm Climate Device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SmartThermCoordinator, device_id: str) -> None:
        """Initialize the climate device."""
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_name = None
        self._attr_unique_id = f"smarttherm_{self._device_id}"
        self._attr_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_target_temperature_step = 0.5
        self._attr_min_temp = 15.0
        self._attr_max_temp = 30.0
        self._attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
        )
        self._attr_preset_modes = ["Scheduled", "Manual", "Off", "Hold"]

    def _get_device(self):
        """Get current device data from coordinator by device_id."""
        if self.coordinator.data:
            for dev in self.coordinator.data:
                if dev.get("device_id") == self._device_id:
                    return dev
        return None

    @property
    def name(self):
        """Return the name of the entity."""
        device = self._get_device()
        return device.get("device_name") if device else f"SmartTherm {self._device_id}"

    @property
    def device_info(self):
        """Return device information."""
        device = self._get_device()
        name = device.get("device_name") if device else f"SmartTherm {self._device_id}"
        return {
            "identifiers": {(DOMAIN, self._device_id)},
            "name": name,
            "manufacturer": "SmartTherm",
            "model": "OCStat Thermostat (HF-LPD100E)",
        }

    @property
    def extra_state_attributes(self):
        """Return device specific state attributes."""
        device = self._get_device()
        attrs = {}
        if device:
            attrs.update({
                "th_work": device.get("th_work"),
                "work_mode": device.get("work_mode"),
                "local_connected": bool(device.get("local_connected", False)),
                "connection_mode": self.coordinator.mode,
                "mac": device.get("mac"),
                "last_local_seen": device.get("last_local_seen"),
            })
        return attrs

    @property
    def native_current_temperature(self):
        """Return the current room temperature."""
        device = self._get_device()
        if device and "inside_temparature" in device:
            try:
                return float(device["inside_temparature"]) / 10.0
            except (ValueError, TypeError):
                return None
        return None

    @property
    def native_target_temperature(self):
        """Return target set temperature."""
        device = self._get_device()
        if device:
            val = device.get("current_temprature") or device.get("autoTemp")
            if val is not None:
                try:
                    return float(val) / 10.0
                except (ValueError, TypeError):
                    return None
        return None

    @property
    def hvac_mode(self):
        """Return HVAC mode: OFF if work_mode == 4 OR th_work == 0, else HEAT."""
        device = self._get_device()
        if device:
            work_mode = str(device.get("work_mode"))
            th_work = str(device.get("th_work"))
            if work_mode == "4" or th_work == "0":
                return HVACMode.OFF
            return HVACMode.HEAT
        return HVACMode.OFF

    @property
    def hvac_action(self):
        """Return current action based strictly on th_work."""
        device = self._get_device()
        if device:
            th_work = str(device.get("th_work"))
            if th_work == "1":
                return HVACAction.HEATING
            work_mode = str(device.get("work_mode"))
            if work_mode == "4" or th_work == "0":
                return HVACAction.OFF
            return HVACAction.IDLE
        return None

    @property
    def preset_mode(self):
        """Return current preset mode based on work_mode."""
        device = self._get_device()
        if device:
            work_mode = str(device.get("work_mode"))
            mode_map = {"0": "Scheduled", "1": "Manual", "4": "Off", "5": "Hold"}
            return mode_map.get(work_mode, "Scheduled")
        return "Scheduled"

    async def async_set_temperature(self, **kwargs):
        """Set target temperature."""
        temperature = kwargs.get("temperature")
        if temperature is None:
            return

        temp_int = int(round(temperature * 10))
        device = self._get_device()
        current_work_mode = str(device.get("work_mode", "1")) if device else "1"
        work_mode = "1" if current_work_mode not in ["0", "5"] else current_work_mode

        await self._send_command(temp_int, work_mode)

    async def async_set_hvac_mode(self, hvac_mode):
        """Set HVAC mode."""
        work_mode = "4" if hvac_mode == HVACMode.OFF else "1"
        device = self._get_device()
        temp_int = (
            int(device.get("current_temprature") or device.get("autoTemp", 185))
            if device
            else 185
        )

        await self._send_command(temp_int, work_mode)

    async def async_set_preset_mode(self, preset_mode):
        """Set preset mode (Scheduled, Manual, Off, Hold)."""
        mode_map = {"Scheduled": "0", "Manual": "1", "Off": "4", "Hold": "5"}
        work_mode = mode_map.get(preset_mode, "0")

        device = self._get_device()
        temp_int = (
            int(device.get("current_temprature") or device.get("autoTemp", 185))
            if device
            else 185
        )

        await self._send_command(temp_int, work_mode)

    async def _send_command(self, temp_int: int, work_mode: str) -> None:
        """Send command according to configured connection mode."""
        if self.coordinator.use_local:
            sent_local = await self.coordinator.async_send_local_command(
                self._device_id, int(work_mode), temp_int
            )
            if sent_local:
                return

        if not self.coordinator.use_cloud:
            raise HomeAssistantError(
                f"SmartTherm {self._device_id} is not connected locally (mode={self.coordinator.mode})"
            )

        if not self.coordinator.token or not self.coordinator.user_id:
            raise HomeAssistantError(
                f"SmartTherm {self._device_id} has no cloud credentials configured"
            )

        url = f"{OCSTAT_API_BASE}/setThermostatWorkModeNew"
        params = {
            "current_temprature": str(temp_int),
            "device_id": self._device_id,
            "messageId": "8535",
            "token": self.coordinator.token,
            "user_id": self.coordinator.user_id,
            "work_mode": work_mode,
        }
        headers = {
            "User-Agent": "OCS100/6.2.0 (iPhone; iOS 27.0; Scale/3.00)",
        }

        session = async_get_clientsession(self.hass)
        try:
            async with async_timeout.timeout(10):
                async with session.get(url, params=params, headers=headers) as response:
                    if response.status >= 400:
                        raise HomeAssistantError(
                            f"SmartTherm API returned HTTP {response.status}"
                        )
                    await response.text()
                    await asyncio.sleep(2)
                    await self.coordinator.async_request_refresh()
        except HomeAssistantError:
            raise
        except Exception as err:
            raise HomeAssistantError(f"Failed to send command to SmartTherm: {err}") from err
