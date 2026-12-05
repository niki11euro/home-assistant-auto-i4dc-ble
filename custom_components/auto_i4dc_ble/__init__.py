"""Independent, raw-packet-only auto-i4dc BLE presence integration."""

from __future__ import annotations

from typing import Any

import probatio

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, SERVICE_GET_STATUS
from .coordinator import AutoI4DCBLECoordinator

PLATFORMS = [Platform.DEVICE_TRACKER]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Share HA's receiver stream; do not start another Bluetooth scanner."""
    if not hasattr(bluetooth, "async_register_advertisement_callback"):
        raise ConfigEntryError("Auto i4dc BLE requires the Home Assistant 2026.11 Bluetooth API")
    try:
        coordinator = AutoI4DCBLECoordinator(hass, entry)
    except ValueError as exc:
        raise ConfigEntryError("Reconfigure Auto i4dc BLE: private Bluetooth and beacon parameters are missing or invalid") from exc
    entry.runtime_data = coordinator
    try:
        coordinator.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        coordinator.async_stop()
        raise
    entries = hass.data.setdefault(DOMAIN, {})
    entries[entry.entry_id] = coordinator
    if not hass.services.has_service(DOMAIN, SERVICE_GET_STATUS):

        async def async_get_status(call: ServiceCall) -> dict[str, Any]:
            """Return observations without changing tracker or scanner state."""
            current = hass.data.get(DOMAIN, {})
            entry_id = call.data.get("config_entry_id")
            if entry_id is not None:
                if entry_id not in current:
                    raise ServiceValidationError("Unknown Auto i4dc BLE config entry")
                return current[entry_id].async_status()
            return {"entries": {key: value.async_status() for key, value in current.items()}}

        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_STATUS,
            async_get_status,
            schema=probatio.Schema({probatio.Optional("config_entry_id"): cv.string}),
            supports_response=SupportsResponse.ONLY,
        )
    entry.async_on_unload(entry.add_update_listener(_async_update_options))
    return True


async def _async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Do not leave polling timers or packet subscriptions behind."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    entry.runtime_data.async_stop()
    entries = hass.data.get(DOMAIN, {})
    entries.pop(entry.entry_id, None)
    if not entries:
        hass.services.async_remove(DOMAIN, SERVICE_GET_STATUS)
        hass.data.pop(DOMAIN, None)
    return True


async def async_migrate_entry(hass, entry):
    """Use native entry migration; never publish or invent private identities."""
    from .migration import migrate_entry
    from .settings import MIGRATION_FIELDS, validated_data
    return await migrate_entry(hass, entry, domain=DOMAIN, fields=MIGRATION_FIELDS,
                               validator=validated_data, error_factory=ConfigEntryError)
