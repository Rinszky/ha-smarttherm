"""SmartTherm Custom Integration for Home Assistant (Hybrid Local TCP + Cloud)."""
from __future__ import annotations

from datetime import timedelta
import json
import logging
from typing import Any

import async_timeout

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .local_server import (
    DEFAULT_MAC_TO_DEVICE_ID,
    DEFAULT_MAC_TO_NAME,
    LOCAL_TCP_PORT,
    SmartThermLocalServer,
)

_LOGGER = logging.getLogger(__name__)

DOMAIN = "smarttherm"
PLATFORMS = [Platform.CLIMATE]
UPDATE_INTERVAL = timedelta(seconds=60)

CONF_MODE = "mode"
CONF_DEVICE_MAP = "device_map"
MODE_HYBRID = "hybrid"
MODE_LOCAL_ONLY = "local_only"
MODE_CLOUD_ONLY = "cloud_only"

OCSTAT_API_BASE = "https://www.ocstat-thermostat.com/ocstat"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up SmartTherm from a config entry."""
    token = entry.data.get("token", "")
    user_id = entry.data.get("user_id", "")
    mode = entry.options.get(CONF_MODE, entry.data.get(CONF_MODE, MODE_HYBRID))
    message_id = "8535"

    coordinator = SmartThermCoordinator(hass, entry, token, user_id, message_id, mode)
    if coordinator.use_local:
        await coordinator.async_start_local()
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload SmartTherm when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: SmartThermCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        if coordinator.use_local:
            await coordinator.async_stop_local()

    return unload_ok


class SmartThermCoordinator(DataUpdateCoordinator[list[dict[str, Any]]]):
    """Hybrid local TCP + cloud DataUpdateCoordinator for SmartTherm."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        token: str,
        user_id: str,
        message_id: str,
        mode: str = MODE_HYBRID,
    ) -> None:
        """Initialize coordinator."""
        self.entry = entry
        self.token = token
        self.user_id = user_id
        self.message_id = message_id
        self.mode = mode
        self.use_local = mode in (MODE_HYBRID, MODE_LOCAL_ONLY)
        self.use_cloud = mode in (MODE_HYBRID, MODE_CLOUD_ONLY)

        stored_map: dict[str, dict[str, str]] = entry.data.get(CONF_DEVICE_MAP, {})
        self.mac_to_device_id: dict[str, str] = dict(DEFAULT_MAC_TO_DEVICE_ID)
        self.mac_to_name: dict[str, str] = dict(DEFAULT_MAC_TO_NAME)
        for mac, info in stored_map.items():
            mac_l = mac.lower()
            if info.get("device_id"):
                self.mac_to_device_id[mac_l] = info["device_id"]
            if info.get("device_name"):
                self.mac_to_name[mac_l] = info["device_name"]

        self.device_id_to_mac: dict[str, str] = {
            v: k for k, v in self.mac_to_device_id.items()
        }
        self._cloud_cache: dict[str, dict[str, Any]] = {}
        self._cloud_online: bool = True
        self.local_server = SmartThermLocalServer(
            port=LOCAL_TCP_PORT,
            on_state_update=self._handle_local_update,
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )

    async def async_start_local(self) -> None:
        """Start the local TCP server and trigger LAN UDP discovery."""
        await self.local_server.async_start()
        self.hass.async_create_task(self.local_server.async_discover_and_provision())

    async def async_stop_local(self) -> None:
        """Stop the local TCP server."""
        await self.local_server.async_stop()

    def _persist_device_map(self) -> None:
        """Persist learned MAC <-> device_id/name mapping in ConfigEntry data."""
        new_map: dict[str, dict[str, str]] = {}
        for mac, dev_id in self.mac_to_device_id.items():
            new_map[mac] = {
                "device_id": dev_id,
                "device_name": self.mac_to_name.get(mac, ""),
            }
        if new_map != self.entry.data.get(CONF_DEVICE_MAP):
            updated_data = dict(self.entry.data)
            updated_data[CONF_DEVICE_MAP] = new_map
            self.hass.config_entries.async_update_entry(self.entry, data=updated_data)

    def _reconcile_cloud_and_local(self) -> None:
        """Learn MAC <-> cloud device_id mapping when both are available."""
        if not self._cloud_cache:
            return
        local_macs = sorted(self.local_server.get_all_states().keys())
        cloud_ids = list(self._cloud_cache.keys())

        # Update stored names for already-mapped devices
        changed = False
        for mac, dev_id in list(self.mac_to_device_id.items()):
            if dev_id in self._cloud_cache:
                name = self._cloud_cache[dev_id].get("device_name")
                if name and self.mac_to_name.get(mac) != name:
                    self.mac_to_name[mac] = name
                    changed = True

        # Auto-pair unmapped local MACs with unmapped cloud devices in sorted order
        unmapped_macs = [m for m in local_macs if m not in self.mac_to_device_id]
        unmapped_ids = [d for d in cloud_ids if d not in self.device_id_to_mac]
        for mac, dev_id in zip(unmapped_macs, unmapped_ids):
            self.mac_to_device_id[mac] = dev_id
            self.device_id_to_mac[dev_id] = mac
            name = self._cloud_cache[dev_id].get("device_name")
            if name:
                self.mac_to_name[mac] = name
            changed = True

        if changed:
            self._persist_device_map()

    @callback
    def _handle_local_update(self, mac: str, local_state: dict[str, Any]) -> None:
        """Merge a real-time local TCP packet into coordinator data."""
        dev_id = self.mac_to_device_id.get(mac, mac)
        self.device_id_to_mac[dev_id] = mac
        self._reconcile_cloud_and_local()

        merged = self._build_merged_list()
        self.async_set_updated_data(merged)

    def get_mac_for_device(self, device_id: str) -> str | None:
        """Return known MAC address for a device_id."""
        if device_id in self.device_id_to_mac:
            return self.device_id_to_mac[device_id]
        if len(device_id) == 12 and all(c in "0123456789abcdef" for c in device_id.lower()):
            return device_id.lower()
        return None

    async def async_send_local_command(
        self, device_id: str, work_mode: int, temp_x10: int
    ) -> bool:
        """Send a command over local TCP if the thermostat is connected locally."""
        mac = self.get_mac_for_device(device_id)
        if not mac:
            return False
        return await self.local_server.async_send_command(mac, work_mode, temp_x10)

    def _build_merged_list(self) -> list[dict[str, Any]]:
        """Combine cached cloud devices with real-time local TCP state."""
        result_by_id: dict[str, dict[str, Any]] = {}

        for dev_id, cloud_dev in self._cloud_cache.items():
            entry = dict(cloud_dev)
            mac = self.device_id_to_mac.get(dev_id)
            if mac:
                local_state = self.local_server.get_state(mac)
                if local_state:
                    entry.update(local_state)
                else:
                    entry["local_connected"] = False
                entry["mac"] = mac
            else:
                entry["local_connected"] = False
            result_by_id[dev_id] = entry

        for mac, local_state in self.local_server.get_all_states().items():
            dev_id = self.mac_to_device_id.get(mac, mac)
            if dev_id not in result_by_id:
                default_name = self.mac_to_name.get(
                    mac, f"SmartTherm {mac[-4:].upper()}"
                )
                entry = {
                    "device_id": dev_id,
                    "device_name": default_name,
                    **local_state,
                }
                result_by_id[dev_id] = entry

        return list(result_by_id.values())

    async def _async_update_data(self) -> list[dict[str, Any]]:
        """Fetch data from cloud API (when enabled & reachable) and merge with local TCP state."""
        if self.use_cloud and self.token and self.user_id:
            url = f"{OCSTAT_API_BASE}/getDeviceListNew"
            params = {
                "messageId": self.message_id,
                "token": self.token,
                "user_id": self.user_id,
            }
            session = async_get_clientsession(self.hass)
            try:
                async with async_timeout.timeout(10):
                    async with session.post(url, params=params) as response:
                        text = await response.text()
                        try:
                            data = json.loads(text)
                        except json.JSONDecodeError as err:
                            raise UpdateFailed(f"Invalid JSON from SmartTherm API: {err}") from err

                        if not data.get("statu"):
                            msg = str(data.get("msg") or data.get("message") or "").lower()
                            if any(k in msg for k in ("token", "auth", "login", "expired", "invalid")):
                                raise ConfigEntryAuthFailed("SmartTherm authentication token is invalid or expired")
                            raise UpdateFailed("SmartTherm API returned unsuccessful status")

                        for dev in data.get("devices", []):
                            dev_id = dev.get("device_id")
                            if dev_id:
                                self._cloud_cache[dev_id] = dev
                        self._reconcile_cloud_and_local()
                        if not self._cloud_online:
                            _LOGGER.info("SmartTherm cloud API is back online")
                        self._cloud_online = True
            except ConfigEntryAuthFailed:
                raise
            except Exception as err:
                self._cloud_online = False
                has_local = self.use_local and (
                    bool(self.local_server.get_all_states()) or bool(self._cloud_cache)
                )
                if not has_local:
                    raise UpdateFailed(f"Error communicating with SmartTherm API: {err}") from err
                _LOGGER.warning(
                    "SmartTherm cloud API unreachable (%s); continuing with local TCP/cache",
                    err,
                )

        if self.use_local and not all(
            self.local_server.is_connected(mac) for mac in self.mac_to_device_id
        ):
            self.hass.async_create_task(self.local_server.async_discover_and_provision())

        return self._build_merged_list()
